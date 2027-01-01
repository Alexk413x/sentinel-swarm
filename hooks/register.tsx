import { atom, read, update } from 'claude-code'
import type { BuiltinToolName, EngineInterface, Register, SessionSendAddress, SessionSendResult, UiCopyArgs } from 'claude-code'

import {
  ASK_COLOR,
  BACKGROUND_COLOR,
  CODE_COLOR,
  NO_LEDGER,
  ROLE_COLOR,
  SPANNING_ROLES,
  TODO_MARK,
  TASK_MARK,
  WAIT_COLOR,
  WAIT_GLYPH,
  agentFacts,
  attention,
  closeSpan,
  continuation,
  dimmed,
  directiveLine,
  duration,
  flatten,
  HELP_MARKS,
  HELP_SECTIONS,
  TEST_FRAMES,
  holdForPanel,
  inline,
  isTesting,
  isWorking,
  liveAgents,
  rowState,
  todoCards,
  todosUnread,
  mark,
  markdown,
  openHint,
  panelArgs,
  panelUrl,
  parseWaiting,
  pickModel,
  samePath,
  sectionKeys,
  startHint,
  stepLines,
  swarmSummary,
  taskDetail,
  visible,
  wrap,
} from './panel'
import type { AgentRow, Attention, GroupRow, HoldLedger, IsOpen, PanelQuery, Row, Segment, Span, TaskRow } from './panel'
import type { PanelAgent, PanelAnswer, PanelFetch, PanelSessionWait, PanelSettings, PanelSnapshot, PanelTab, PanelTask, PanelRunView, SentinelSwarmSession, SwarmRow } from '../types'

type Answer = Record<string, unknown> | null
type Owed = {
  session_id: string
  text: string
  wakeup_ids: number[]
}

const ROLE_TYPE = /^swarm-(oracle|manager|lead|coder|driver)$/
const LEDGER_TOOL = /^mcp__swarm-ledger__/
const TOKEN = /^[A-Za-z0-9_-]{32,128}$/
const REPO_HEADER = 'X-Sentinel-Swarm-Repo'
const TRANSPORT_KEY = 'sentinel_swarm_transport'
const FIRED_AT_KEY = 'sentinel_swarm_fired_at'
const RECORDS = '.sentinel-swarm'
const SHIM = `${RECORDS}/hook.py`
const PYTHONS = ['python3', 'python']
const FAST_MS = 10_000
const SLOW_MS: Readonly<Record<string, number>> = { stop: 40_000, session_end: 40_000, permission_wait: 40_000 }
const SHIM_MS = 50_000
const SEND_MS = 15_000
const SEND_RETRY_MS = [2_000, 4_000, 8_000]
const NOT_YET_LIVE = /no live session/i
const SELF_WAKE_MS = 15_000
const COMPACTING_ROLES: ReadonlySet<string> = new Set(['oracle', 'manager', 'lead'])
// `$.session.compact` rejects while a turn runs, so it is not called from turn.complete itself.
const COMPACT_DELAY_MS = 2_000
// Many sessions starting at once can leave ~/.claude.json truncated until a later write completes it.
const CONFIG_UNREADABLE = /JSON Parse error|\.claude\.json\S*\s+is\s+corrupt/i
const WRITE_TOOLS = ['Write', 'Edit', 'MultiEdit', 'NotebookEdit']
const WRITE_TOOL = new RegExp(`^(${WRITE_TOOLS.join('|')})$`)
const SHELL_TOOL = /^(Bash|PowerShell)$/
// Must equal SYNC_POST_TOOLS in mcp/src/swarm_ledger/hooks/events.py.
const SYNC_POST_TOOLS = ['SendMessage', 'PushNotification', 'Monitor', ...WRITE_TOOLS]
const RECEIVED_FROM = ['peer', 'peer-send-message', 'coordinator']
// A hook's allow does not dismiss the dialog of a tool that requires the person.
const PERSON_TOOLS: ReadonlySet<string> = new Set(['AskUserQuestion', 'ExitPlanMode'])
const exactly = (name: BuiltinToolName): RegExp => new RegExp(`^${name}$`)

const PRE_TOOL_GATES: readonly {
  tool: RegExp
  event: string
  role?: string
  skip?: (e: object) => boolean
}[] = [
  { tool: exactly('Agent'), event: 'pre_agent' },
  { tool: exactly('AskUserQuestion'), event: 'pre_ask' },
  { tool: WRITE_TOOL, event: 'pre_write' },
  { tool: SHELL_TOOL, event: 'pre_shell' },
  { tool: exactly('Monitor'), event: 'pre_monitor' },
  // $.session.send runs as a SendMessage call to the target's pipe address, not its session id;
  // the ledger checked the recipient before the mod sent, so the mod's own text passes.
  { tool: exactly('SendMessage'), event: 'pre_send_message', skip: isOwnSend },
  { tool: exactly('Skill'), event: 'pre_skill', role: 'driver' },
  { tool: LEDGER_TOOL, event: 'pre_ledger' },
]
const sessionRef = { plugin: 'sentinel-swarm', key: 'session' } as const
const ELICITATION_REFUSED =
  'sentinel-swarm refuses an MCP elicitation in a swarm role session: no user answers at this session, and no agent ' +
  'approves its own request. Ask through the ledger instead: message_post to your parent, or user_ask(question) for the Oracle.'

let session: SentinelSwarmSession | null | undefined
const sending = new Set<number>()
// Wake-ups whose send outlived SEND_MS: the send may still land, so they are not sent again.
const late = new Set<number>()
const paying = new Set<Promise<void>>()
const sendingTexts = new Map<string, number>()
let selfWakePending = true
let compacting = false
let selfWakeTimer = false
let panelTimer = false
// The ledger server's port and token per repo, read from .sentinel-swarm/ once and read again
// only after a post fails, so a server restarted on a new port is found.
const endpoints = new Map<string, { port: number; token: string }>()

const PANE = 'swarm-run'
const TITLE = 'Swarm'
const OPEN_TOOL = 'mcp__sentinel-swarm__open_panel'
const STATUS_TOOL = 'mcp__sentinel-swarm__swarm_status'
const LEDGER_SERVER = 'swarm-ledger'
const REFRESH_MS = 5_000
const BEAT_MS = 500
const RUN_MS = 30_000
const HEALTH_MS = 2_000
const PANEL_HTTP_MS = 10_000
const LAUNCH_PYTHONS: readonly (readonly string[])[] = [['py', '-3'], ['python3'], ['python']]
const HALT_MS = 180_000
const HALT_COMMANDS = {
  'swarm-pause': { module: 'pause', hint: '[reason]', description: 'Pause the swarm run: each agent finishes its turn, then waits' },
  'swarm-stop': { module: 'stop', hint: '[reason]', description: 'Stop every swarm session now so you can take over' },
  'swarm-resume': { module: 'resume', hint: '', description: 'Resume a paused or stopped swarm run' },
} as const
type HaltCommand = keyof typeof HALT_COMMANDS
const REPO_INPUT = {
  type: 'object',
  properties: { repo: { type: 'string', description: 'Absolute path of the host repo' } },
} as const

const fetched = atom(
  { plugin: 'sentinel-swarm', key: 'panelFetch' } as const,
  { snapshot: null, sessions: [], running: false, problem: null, at: null } as PanelFetch,
  { shape: 'fetch-4' },
)
const showEnded = atom({ plugin: 'sentinel-swarm', key: 'panelShowEnded' } as const, false, { shape: 'show-ended-1' })
const chosenRepo = atom({ plugin: 'sentinel-swarm', key: 'panelRepo' } as const, '', { shape: 'repo-1' })
const opened = atom({ plugin: 'sentinel-swarm', key: 'panelOpen' } as const, {} as Record<string, boolean>, { shape: 'open-1' })
const openTask = atom({ plugin: 'sentinel-swarm', key: 'panelOpenTask' } as const, '', { shape: 'open-task-1' })
const openAgent = atom({ plugin: 'sentinel-swarm', key: 'panelOpenAgent' } as const, '', { shape: 'open-agent-1' })
const foldedCards = atom({ plugin: 'sentinel-swarm', key: 'panelFolded' } as const, {} as Record<string, boolean>, { shape: 'folded-1' })
const openDirective = atom({ plugin: 'sentinel-swarm', key: 'panelOpenDirective' } as const, '', { shape: 'open-directive-1' })
const openBrief = atom({ plugin: 'sentinel-swarm', key: 'panelOpenBrief' } as const, '', { shape: 'open-brief-1' })
const notice = atom({ plugin: 'sentinel-swarm', key: 'panelNotice' } as const, '', { shape: 'notice-1' })
const answers = atom({ plugin: 'sentinel-swarm', key: 'panelAnswers' } as const, {} as Record<string, PanelAnswer>, { shape: 'answers-1' })
const swarmRow = atom(
  { plugin: 'sentinel-swarm', key: 'swarmRow' } as const,
  { phase: 'none', open: 0, asks: 0, agents: 0, background: 0, confirmStop: false } as SwarmRow,
  { shape: 'row-3' },
)
// Counts half seconds, modulo 4, while the open pane shows a working or testing agent.
const beat = atom({ plugin: 'sentinel-swarm', key: 'panelBeat' } as const, 0, { shape: 'beat-2' })
const panelTab = atom({ plugin: 'sentinel-swarm', key: 'panelTab' } as const, 'run' as PanelTab, { shape: 'tab-2' })
const TASKS_KEY = 'tasks:'
const DIRECTIVES_SHOWN = 5
const PANEL_TABS: readonly { id: PanelTab; label: string }[] = [
  { id: 'run', label: 'Run' },
  { id: 'messages', label: 'Messages' },
  { id: 'settings', label: 'Settings' },
  { id: 'help', label: 'Help' },
]
const panelSettings = atom({ plugin: 'sentinel-swarm', key: 'panelSettings' } as const, null as PanelSettings | null, { shape: 'settings-1' })
const ROW_MS = 15_000
const CONFIRM_MS = 5_000
const SWARM_GREEN = '#008700'
const SWARM_ORANGE = '#d75f00'
const CONTROL_TOOL = 'mcp__sentinel-swarm__swarm_control'
const USER_ORIGINS: readonly string[] = ['composer', 'bridge']
const QUEUED_KEY = 'queued:'
const NOT_SENT = 'Not sent'

let refreshing = false
let rowRead = false
let serverUp = false
// True while the turn in flight is one the user started.
let userTurn = false
let prompted = false
let refreshAgain = false

export const register: Register = on => {
  on('prompt.submit', async ($, e, next) => {
    // A command-line prompt is stamped `composer`, and the ledger starts and resumes agents with one.
    const launched = !prompted && (await active($)) !== null
    prompted = true
    userTurn = !launched && USER_ORIGINS.includes(e.origin.kind)
    return next(e)
  }).catch(($, e, next) => next(e))

  on('classic.SessionStart', async ($, e, next) => {
    const s = await adopt($, e)
    if (s === null) return next(e)
    keepSelfWake($)
    const answer = await runHook($, s, 'session_start', { ...e, [TRANSPORT_KEY]: 'mod' }).catch(() => null)
    const result = await next(e)
    const text = field(answer, 'additionalContext')
    return text === undefined ? result : { ...result, additionalContext: [...(result.additionalContext ?? []), text] }
  }).catch(($, e, next) => next(e))

  for (const { tool, event, role, skip } of PRE_TOOL_GATES) {
    on('tool.call', { tool }, ($, e, next) => (skip?.(e) ? next(e) : judge($, e, next, event, role))).catch(($, e, next) =>
      next.called ? next(e) : { deny: cannotCheck(next.error) },
    )
  }

  on('tool.check', async ($, e, next) => {
    const verdict = await next(e)
    if (
      verdict.decision !== 'ask' ||
      verdict.plugin !== undefined ||
      e.approver !== 'person' ||
      e.tool_use_id === undefined ||
      PERSON_TOOLS.has(e.tool)
    ) {
      return verdict
    }
    const s = await active($)
    if (s === null) return verdict
    return holdForPanel(heldIn($, s, e.tool, e.input, verdict.reason), verdict, next.signal)
  }).catch(($, e, next) => next(e))

  on('classic.PostToolUse', async ($, e, next) => {
    const s = await active($)
    if (s === null) return next(e)
    const payload = { ...e, [TRANSPORT_KEY]: 'mod' }
    if (SYNC_POST_TOOLS.includes(e.tool_name)) {
      await runHook($, s, 'post_any', payload).catch(() => null)
    } else {
      void runHook($, s, 'post_activity', { ...payload, [FIRED_AT_KEY]: new Date().toISOString() }).catch(() => null)
    }
    if (s.role === 'coder' && SHELL_TOOL.test(e.tool_name)) {
      await runHook($, s, 'post_shell', payload).catch(() => null)
    }
    if (LEDGER_TOOL.test(e.tool_name)) {
      selfWakePending = true
      void pay($, s)
    }
    return next(e)
  }).catch(($, e, next) => next(e))

  on('classic.Elicitation', async ($, e, next) => {
    const s = await active($)
    return s === null ? next(e) : { block: ELICITATION_REFUSED }
  }).catch(($, e, next) => next(e))

  on('classic.PreCompact', async ($, e, next) => {
    const s = await active($)
    if (s !== null) await runHook($, s, 'pre_compact', { ...e, [TRANSPORT_KEY]: 'mod', planned: compacting }).catch(() => null)
    return next(e)
  }).catch(($, e, next) => next(e))

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    const s = await active($)
    if (s !== null && COMPACTING_ROLES.has(s.role) && e.agentId === undefined && e.reason === 'answer') {
      $.clock.after(COMPACT_DELAY_MS, () => void compactIfWaiting($, s).catch(err => $.ui.log(`sentinel-swarm: not compacted: ${errorText(err)}`, { to: 'debug' })))
    }
    return result
  }).catch(($, e, next) => next(e))

  on('classic.Stop', async ($, e, next) => {
    const s = await active($)
    if (s === null) return next(e)
    await Promise.all(paying)
    await pay($, s)
    const answer = await runHook($, s, 'stop', { ...e, [TRANSPORT_KEY]: 'mod' }).catch(() => null)
    const result = await next(e)
    const reason = isRecord(answer) && answer.decision === 'block' ? String(answer.reason ?? '') : undefined
    // The continuation a block starts is the ledger's work, not the user's.
    if (reason) userTurn = false
    return reason ? { ...result, block: reason } : result
  }).catch(($, e, next) => next(e))

  on('classic.SessionEnd', async ($, e, next) => {
    const s = await active($)
    if (s !== null) await runHook($, s, 'session_end', { ...e, [TRANSPORT_KEY]: 'mod' }).catch(() => null)
    return next(e)
  }).catch(($, e, next) => next(e))

  // SendMessage resolves a name after the hooks, and a stale or Remote Control session can carry
  // the same name: a swarm session name goes to the live session by id instead.
  on('session.send', async ($, e, next) => {
    const s = await active($)
    if (s === null || e.origin.kind !== 'model' || e.agentId !== undefined) return next(e)
    const answer = await post($, s, 'send_target', { ...base(s), to: e.to }).catch(() => null)
    const sessionId = isRecord(answer) && typeof answer.session_id === 'string' ? answer.session_id : null
    if (sessionId === null) return next(e)
    return sendOwn($, { sessionId }, e.text)
  }).catch(($, e, next) => next(e))

  on('session.receive', async ($, e, next) => {
    const s = await active($)
    if (s === null || e.agentId !== undefined || !RECEIVED_FROM.includes(e.origin.kind)) return next(e)
    const taken = await post($, s, 'inbox_take', base(s)).catch(() => null)
    const claim = isRecord(taken) && typeof taken.claim === 'string' ? taken.claim : null
    if (claim === null) return next(e)
    let result: Awaited<ReturnType<typeof next>>
    try {
      result = await next({ ...e, text: withInbox(e.text, taken) })
    } catch (err) {
      await post($, s, 'inbox_release', { ...base(s), claim }).catch(() => null)
      throw err
    }
    const settle = result.consumed === undefined ? 'inbox_ack' : 'inbox_release'
    await post($, s, settle, { ...base(s), claim }).catch(() => null)
    return result
  }).catch(($, e, next) => next(e))

  on('session.start', async ($, e, next) => {
    for (const [name, command] of Object.entries(HALT_COMMANDS)) {
      await $.command.register({ name, description: command.description, argumentHint: command.hint, immediate: true })
    }
    await $.tool.register({
      name: 'swarm_control',
      description:
        'Pauses, stops, or resumes the sentinel-swarm run in this repo. When the user asks to pause, stop, halt, kill, ' +
        'or resume the swarm or its agents, call this at once, without checking swarm_status first: that reports a ' +
        'paused run as not running while its sessions can still be alive. pause lets each agent finish its turn; stop ' +
        'ends every swarm session now; resume continues. It works only on a turn the user started.',
      inputSchema: {
        type: 'object',
        properties: {
          action: { type: 'string', enum: ['pause', 'stop', 'resume'] },
          reason: { type: 'string', description: "Why, in the user's words" },
        },
        required: ['action'],
      },
      isDeferred: false,
    })
    // A role's `tools` allowlist omits these two, and registering a tool it cannot see blocks for 8 s.
    if ((await active($)) === null) {
      await $.tool.register({
        name: 'open_panel',
        description:
          "Opens the sentinel-swarm side panel, which shows a repo's swarm runs, past and active, with each run's agents as a " +
          'tree (Oracle, Managers, Leads, Coders), their status, and the phases, modules, and files they work on. With no ' +
          'active run it shows how to start one. Call it when the user asks to see the swarm, its agents, its past runs, or ' +
          "the run's hierarchy. Pass repo to read another repo; leave it out to keep the repo the panel already reads, or " +
          'the session folder.',
        inputSchema: REPO_INPUT,
        isDeferred: true,
      })
      await $.tool.register({
        name: 'swarm_status',
        description:
          'Reports whether a sentinel-swarm run is active in a repo, as JSON {"running": boolean, "repo": string, ' +
          '"tasks": {"open": number, "done": number} | null, "agents": [{"session_id": string, "name": string, "role": string, ' +
          '"run_id": number, "ended": boolean}]}. running is true while the ledger server of the repo answers. tasks counts the ' +
          'phases, modules, and files of the ledger in active runs, each once: done are those with status done, open are the rest. ' +
          'agents lists every started agent of the active runs, ended ones included; session_id is the Claude Code session id ' +
          'of the agent, which names its task list folder under ~/.claude/tasks. With no active run, tasks is null and agents is ' +
          'empty; tasks is also null when the ledger snapshot cannot be read. Leave repo out for the session folder.',
        inputSchema: REPO_INPUT,
        isDeferred: true,
      })
    }
    void autoSetup($).catch(err => $.ui.log(`sentinel-swarm: setup did not run: ${errorText(err)}`, { to: 'debug' }))
    void pollRow($).catch(() => undefined)
    $.clock.every(ROW_MS, () => void pollRow($).catch(() => undefined))
    if (!panelTimer) {
      panelTimer = true
      $.clock.every(REFRESH_MS, () => void refreshIfOpen($).catch(() => undefined))
      $.clock.every(BEAT_MS, () => void beatIfWorking($).catch(() => undefined))
    }
    if ((await active($)) !== null) keepSelfWake($)
    return next(e)
  })

  for (const name of Object.keys(HALT_COMMANDS) as HaltCommand[]) {
    on('command.run', { command: name }, async ($, e) => {
      const text = await halt($, name, e.args.trim())
      void readRow($).catch(() => undefined)
      return { text }
    })
  }

  // The ledger CLI passes no role shell gate, so this is the gate: only the user halts a run.
  on('tool.call', { tool: CONTROL_TOOL }, async ($, e) => {
    const input = e as unknown as { action?: unknown; reason?: unknown; agentId?: unknown }
    if (input.agentId !== undefined || !userTurn) {
      return { deny: 'Only the user pauses, stops, or resumes the swarm run. Ask them, or tell them to type /swarm-pause or /swarm-stop.' }
    }
    const name = `swarm-${String(input.action)}`
    if (!(name in HALT_COMMANDS)) return { deny: 'action must be pause, stop, or resume' }
    const text = await halt($, name as HaltCommand, typeof input.reason === 'string' ? input.reason.trim() : '')
    void readRow($).catch(() => undefined)
    return { result: text }
  }).catch((_$, _e, next) => ({ result: `The swarm run did not change: ${errorText(next.error)}` }))

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const row = await read($, swarmRow)
    if (row.phase === 'none' || e.props.hasSurvey || e.props.isCollapsed) return next(e)
    const { Box, Button, Text } = $.ui.resolve(e)
    return (
      <Box flexDirection="row" gap={1}>
        <Box flexDirection="row">
          <Text bold color={row.phase === 'running' ? SWARM_GREEN : SWARM_ORANGE}>
            ⌬{' '}
          </Text>
          <Button key="swarm-open" plain onPress={() => void act($, 'The swarm panel did not open', () => openPanel($, ''))}>
            <Text bold color={row.phase === 'running' ? SWARM_GREEN : SWARM_ORANGE}>
              SWARM
            </Text>
          </Button>
        </Box>
        {row.agents > 0 && <Text>{row.agents === 1 ? '1 agent' : `${row.agents} agents`}</Text>}
        {row.background > 0 && <Text color="suggestion">{`${row.background} bg`}</Text>}
        {row.open > 0 && <Text dimColor>{row.open === 1 ? '1 task left' : `${row.open} tasks left`}</Text>}
        {haltButtons($, $.ui.resolve(e), row.phase, row.confirmStop)}
        {row.asks > 0 && (
          <Button
            key="swarm-asks"
            plain
            onPress={() =>
              void act($, 'The swarm panel did not open', async () => {
                await update($, panelTab, () => 'run' as const)
                await openPanel($, '')
              })
            }
          >
            <Text bold color={ASK_COLOR}>
              {WAIT_GLYPH} {row.asks === 1 ? 'needs you' : `${row.asks} need you`}
            </Text>
          </Button>
        )}
      </Box>
    )
  })

  on('tool.call', { tool: OPEN_TOOL }, async ($, e) => ({ result: await openPanel($, typeof e.repo === 'string' ? e.repo : '') })).catch(
    (_$, _e, next) => ({ result: `The swarm panel did not open: ${errorText(next.error)}` }),
  )

  on('tool.call', { tool: STATUS_TOOL }, async ($, e) => {
    const repo = (typeof e.repo === 'string' && e.repo.trim()) || (await $.session.cwd())
    if (!(await isRunning($, repo))) return { result: JSON.stringify({ running: false, repo, tasks: null, agents: [] }) }
    const snapshot = await fetchSnapshot($, repo, { waiting: [], detail: '', brief: '', todos: false }).catch(() => null)
    const summary = snapshot === null ? { tasks: null, agents: [] } : swarmSummary(snapshot.runs)
    return { result: JSON.stringify({ running: true, repo, ...summary }) }
  }).catch((_$, _e, next) => ({ result: `The swarm status is unknown: ${errorText(next.error)}` }))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const elements = $.ui.resolve(e)
    const { Box, Text, Button } = elements
    const Input = 'Input' in elements ? elements.Input : undefined
    const width = Math.max(20, e.props.bodyColumns)
    const { snapshot, sessions, running, problem, at } = await read($, fetched)
    const withEnded = await read($, showEnded)
    const open = await read($, opened)
    const runs = snapshot?.runs ?? []
    const tab = await read($, panelTab)
    const { confirmStop } = await read($, swarmRow)
    const repo = await repoOf($)
    const asks = runs.map(view => attention(view, sessions ?? []))
    const asksOf = (name: string, index: number) => (asks[index] ?? []).filter(item => item.agent === name)
    const shownTask = await read($, openTask)
    const shownAgent = await read($, openAgent)
    const folded = await read($, foldedCards)
    const shownDirective = await read($, openDirective)
    const failure = await read($, notice)
    const drafts = await read($, answers)
    const step = await read($, beat)
    const now = at === null ? Date.now() : Date.parse(at)
    const agentKey = (agent: PanelAgent) => agent.agent_id ?? `${QUEUED_KEY}${agent.name}`
    const toggleAgent = (agent: PanelAgent) =>
      void act($, 'The agent card did not open', async () => {
        await closeTask()
        const key = agentKey(agent)
        await update($, openAgent, current => (current === key ? '' : key))
        await refresh($, true)
      })
    const isOpen: IsOpen = (key, fallback) => (key.includes('#') ? key === shownTask : (open[key] ?? fallback))
    const closeTask = async () => {
      await update($, openTask, () => '')
      await update($, openBrief, () => '')
    }
    const toggleTask = (key: string, task: PanelTask) =>
      void act($, 'The task did not open', async () => {
        const closing = shownTask === key
        await update($, openTask, () => (closing ? '' : key))
        await update($, openBrief, () => (closing || !task.has_brief ? '' : task.id))
        if (!closing && task.has_brief) await refresh($, true)
      })
    const toggle = (key: string, fallback: boolean) =>
      void act($, 'The section did not change', async () => {
        await closeTask()
        await update($, opened, held => ({ ...held, [key]: !(held[key] ?? fallback) }))
      })
    const setAll = (value: boolean) =>
      void act($, 'The sections did not change', async () => {
        await closeTask()
        await update($, opened, () => Object.fromEntries(sectionKeys(runs).map(key => [key, value])))
      })

    const controls = (
      <Box flexDirection="row" gap={1}>
        <Button
          key="ended"
          onPress={() =>
            void act($, 'The list did not change', async () => {
              await closeTask()
              await update($, showEnded, shown => !shown)
            })
          }
        >
          {withEnded ? 'hide ended' : 'show ended'}
        </Button>
        <Button key="collapse" onPress={() => setAll(false)}>
          collapse all
        </Button>
        <Button key="expand" onPress={() => setAll(true)}>
          expand all
        </Button>
        <Button
          key="refresh"
          onPress={() =>
            void act($, 'The panel did not refresh', async () => {
              await closeTask()
              await refresh($, true)
            })
          }
        >
          refresh
        </Button>
        {at !== null && <Text dimColor>updated {new Date(at).toLocaleTimeString()}</Text>}
      </Box>
    )
    const alerts = [
      ...(failure !== ''
        ? [
            <Text color="error" key="notice">
              {failure}
            </Text>,
          ]
        : []),
      ...(problem !== null
        ? [
            <Text color="error" key="problem">
              {problem}
            </Text>,
          ]
        : []),
    ]

    const hint = at === null ? [] : startHint(runs, running)
    const howToStart = hint.length > 0 && (
      <Box flexDirection="column" borderStyle="round" borderColor={ROLE_COLOR.oracle} paddingX={1}>
        {hint.map((text, i) => (
          <Text key={String(i)} bold={i === 0} dimColor={i > 0}>
            {text}
          </Text>
        ))}
      </Box>
    )

    const segments = (parts: readonly Segment[]) =>
      parts.map((part, i) => (
        <Text key={String(i)} color={part.color}>
          {part.text}
        </Text>
      ))

    const taskButton = (key: string, task: PanelTask) => {
      const [glyph, color] = TASK_MARK[task.status] ?? ['○', undefined]
      const waiting = color === undefined
      return (
        <Box flexShrink={1} minWidth={4} flexDirection="row" marginLeft={2}>
          <Box flexShrink={1} minWidth={1}>
            <Button key={key} plain onPress={() => toggleTask(key, task)}>
              <Text dimColor={waiting} wrap="truncate-start">
                {task.name}
              </Text>
            </Button>
          </Box>
          <Box flexShrink={0}>
            <Text color={color} dimColor={waiting}>
              {' '}
              {glyph}
            </Text>
          </Box>
        </Box>
      )
    }

    const detailLines = (key: string, task: PanelTask, lead: readonly Segment[]) => {
      const room = Math.max(20, width - 6 - lead.reduce((n, part) => n + part.text.length, 0))
      return [...taskDetail(task, room), []].map((spans, i) => (
        <Box key={`${key}:${i}`} flexDirection="row">
          <Box flexShrink={0}>
            <Text>
              {segments(lead)}
              {'  '}
            </Text>
          </Box>
          <Button key={`${key}:${i}`} plain onPress={() => void act($, 'The task did not close', closeTask)}>
            {spans.length === 0 || spans.every(span => span.text === '') ? (
              <Text> </Text>
            ) : (
              spans.map((span, s) => (
                <Text key={String(s)} bold={span.bold} italic={span.italic} dimColor={span.dim} color={span.code ? CODE_COLOR : undefined}>
                  {span.text}
                </Text>
              ))
            )}
          </Button>
        </Box>
      ))
    }

    const taskLine = (row: TaskRow) => (
      <Box key={row.key} flexDirection="column">
        <Box flexDirection="row">
          <Box flexShrink={0}>
            <Text>{segments(row.prefix)}</Text>
          </Box>
          <Box flexGrow={1} />
          {taskButton(row.key, row.task)}
        </Box>
        {row.open && detailLines(row.key, row.task, continuation(row.prefix))}
      </Box>
    )

    const askBox = (item: Attention, indent: number) => {
      const answer = drafts[item.key]
      const failed = answer?.note?.startsWith(NOT_SENT) ?? false
      const where =
        item.directiveId === null || Input !== undefined
          ? item.where
          : `Answer it with the directive command in /sentinel-swarm:run, with --reply-to ${item.directiveId}.`
      const answerKey = `answer:${item.key}`
      const answerable = item.directiveId !== null && Input !== undefined
      const focusAnswer = () =>
        void act($, 'The answer field did not take focus', async () => {
          const moved = await $.ui.focus({ requestId: PANE, key: answerKey })
          if (moved.deny !== undefined) throw new Error(moved.deny)
        })
      const toChat = (ask: string) =>
        void act($, 'The chat box was not filled', () => fillChat($, item.directiveId ?? 0, ask))
      const heading = (
        <Text bold color={WAIT_COLOR}>
          {folded[item.key] ? '▸' : '▾'} {WAIT_GLYPH} {item.title}
        </Text>
      )
      return (
        <Box
          key={item.key}
          flexDirection="column"
          marginLeft={indent}
          borderStyle="round"
          borderColor={ASK_COLOR}
          paddingX={1}
        >
          <Box key={`head:${item.key}`} flexDirection="row" justifyContent="space-between" gap={1}>
            <Button key={`fold:${item.key}`} plain onPress={() => void act($, 'The card did not fold', () => update($, foldedCards, held => ({ ...held, [item.key]: !held[item.key] })))}>
              {heading}
            </Button>
            {item.at !== null && !Number.isNaN(Date.parse(item.at)) && (
              <Text key={`at:${item.key}`} dimColor>
                {new Date(item.at).toLocaleTimeString()}
              </Text>
            )}
          </Box>
          {!folded[item.key] && item.lines.map((text, i) =>
            answerable ? (
              <Button key={`ask:${item.key}:${i}`} plain onPress={focusAnswer}>
                <Text>{text === '' ? ' ' : text}</Text>
              </Button>
            ) : (
              <Text key={String(i)}>{text === '' ? ' ' : text}</Text>
            ),
          )}
          {!folded[item.key] && where !== '' && item.permissionId === null && <Text dimColor>{where}</Text>}
          {item.directiveId !== null && (
            <Box key={`prefill:${item.key}`} flexDirection="row" justifyContent="space-between" gap={1} marginTop={1}>
              <Box flexDirection="row" gap={1}>
                <Text dimColor>Agent:</Text>
                <Button key={`read:${item.key}`} onPress={() => toChat(`Read Directive #${item.directiveId} `)}>
                  Read →
                </Button>
                <Button key={`fix:${item.key}`} onPress={() => toChat(`Read Directive #${item.directiveId} and solve the issue there`)}>
                  Fix →
                </Button>
              </Box>
              <Button key={`copy:${item.key}`} onPress={press => void act($, 'The directive was not copied', () => copyText($, item.directiveId ?? 0, copyable(item), press.surface))}>
                Copy
              </Button>
            </Box>
          )}
          {item.permissionId !== null && (
            <Box key={`decide:${item.key}`} flexDirection="row" gap={1}>
              <Button key={`allow:${item.key}`} onPress={() => void act($, 'The permission request was not answered', () => answerPermission($, item.permissionId ?? 0, true))}>
                Allow
              </Button>
              <Button key={`deny:${item.key}`} onPress={() => void act($, 'The permission request was not answered', () => answerPermission($, item.permissionId ?? 0, false))}>
                Deny
              </Button>
              <Text dimColor>{where}</Text>
            </Box>
          )}
          {item.directiveId !== null && Input !== undefined && (
            <Box key={`field:${item.key}`} flexDirection="column" marginTop={1}>
              <Box key={`row:${item.key}`} flexDirection="row" backgroundColor="userMessageBackground">
                <Box flexShrink={0}>
                  <Text dimColor>: </Text>
                </Box>
                <Box flexDirection="column" flexGrow={1} flexShrink={1}>
                  <Input
                    key={answerKey}
                    autoFocus
                    placeholder={`Reply to Directive ${item.directiveId}...`}
                    rows={(answer?.draft ?? '').length > 40 || (answer?.draft ?? '').includes('\n') ? 3 : 1}
                    submitLabel="send"
                    value={answer?.draft ?? ''}
                    onInput={value => void act($, 'Your typing was not kept', () => keepDraft($, item.key, value))}
                    onSubmit={value => void act($, 'Your answer was not sent', () => replyTo($, item.key, item.directiveId ?? 0, value))}
                  />
                </Box>
              </Box>
            </Box>
          )}
          {answer?.note && (
            <Text key={`note:${item.key}`} color={answer.sent ? 'success' : failed ? 'error' : undefined} dimColor={!answer.sent && !failed}>
              {answer.note}
            </Text>
          )}
        </Box>
      )
    }

    const agentCard = (agent: PanelAgent, key: string, indent: number, asked: readonly Attention[]) => {
      const color = ROLE_COLOR[agent.role]
      const steps = agent.queued ? ['It has no session yet.'] : stepLines(agent.recent, now)
      return (
        <Box key={`${key}:card`} flexDirection="column" marginLeft={indent} borderStyle="round" borderColor={color} paddingX={1}>
          <Box flexDirection="row">
            <Text bold color={color}>
              {agent.name}
            </Text>
            <Box flexGrow={1} />
            <Button key={`${key}:card-close`} plain onPress={() => void act($, 'The card did not close', () => update($, openAgent, () => ''))}>
              <Text dimColor>close</Text>
            </Button>
          </Box>
          {agentFacts(agent, now).map((text, i) => (
            <Text key={`fact:${i}`} dimColor>
              {text}
            </Text>
          ))}
          {asked.map(item => (
            <Text key={`asks:${item.key}`} color={WAIT_COLOR}>
              {WAIT_GLYPH} {item.title}: {item.lines[0] ?? ''}
            </Text>
          ))}
          {agent.task !== null && (
            <Text key="task" dimColor>
              task: {agent.task.name} ({agent.task.state})
            </Text>
          )}
          <Text bold>Recent steps</Text>
          {steps.map((text, i) => (
            <Text key={`step:${i}`} wrap="truncate-end">
              {text}
            </Text>
          ))}
          <Text dimColor>{openHint(agent)}</Text>
        </Box>
      )
    }

    const groupLine = (row: GroupRow) => (
      <Box key={row.key} flexDirection="row">
        <Box flexShrink={0}>
          <Text>{segments(row.prefix)}</Text>
        </Box>
        <Button key={row.key} plain onPress={() => toggle(row.key, row.open)}>
          <Text dimColor>
            {row.open ? '▾ ' : '▸ '}
            {row.label} ({row.count})
          </Text>
        </Button>
      </Box>
    )

    const line = (row: AgentRow, index: number) => {
      const agent = row.agent
      const role = ROLE_COLOR[agent.role]
      const asked = agent.ended_at === null ? asksOf(agent.name, index) : []
      const [glyph, alert] = mark(agent, asked.length > 0, step)
      const badges = `${agent.unread ? ` ✉${agent.unread}` : ''}${agent.owed ? ` ↯${agent.owed}` : ''}`
      const taskKey = `${row.key}#task`
      const dim = asked.length === 0 && dimmed(agent)
      const bold = agent.role === 'oracle' || agent.role === 'manager'
      const fold =
        row.toggle === null ? null : (
          <Button key={`${row.key}:fold`} plain onPress={() => toggle(row.key, true)}>
            <Text color={role} dimColor={dim}>
              {row.toggle.open ? '▾ ' : '▸ '}
            </Text>
          </Button>
        )
      const title = (
        <Button key={row.key} plain onPress={() => toggleAgent(agent)}>
          <Text color={role} bold={bold} dimColor={dim}>
            {row.toggle === null ? agent.name : `${agent.name} (${row.hidden})`}
          </Text>
        </Button>
      )
      const lead = [...continuation(row.prefix), { text: row.followed ? '│ ' : '  ', color: role }]
      const indent = lead.reduce((n, part) => n + part.text.length, 0)
      return (
        <Box key={row.key} flexDirection="column">
          <Box flexDirection="row">
            <Box flexShrink={0}>
              <Text dimColor={dim}>
                {segments(row.prefix)}
                <Text color={alert ?? role}>{glyph} </Text>
              </Text>
            </Box>
            {fold}
            <Box key={`${row.key}:name`} flexShrink={0}>
              {title}
            </Box>
            {agent.background > 0 && (
              <Box flexShrink={0}>
                <Text color={BACKGROUND_COLOR} dimColor={dim}>
                  {' '}
                  {agent.background}
                </Text>
              </Box>
            )}
            <Box flexGrow={1} flexShrink={1}>
              <Text dimColor wrap="truncate-end">
                {badges}
              </Text>
            </Box>
            {agent.task !== null && taskButton(taskKey, agent.task)}
          </Box>
          {agent.task !== null && row.taskOpen && detailLines(taskKey, agent.task, lead)}
          {shownAgent === agentKey(agent) && agentCard(agent, row.key, indent, asked)}
          {asked.map(item => (
            <Text key={`under:${item.key}`} wrap="truncate-end">
              {segments(lead)}
              <Text color={WAIT_COLOR}>
                {WAIT_GLYPH} {item.title}
              </Text>
              <Text dimColor> · answer it under Waiting on you</Text>
            </Text>
          ))}
        </Box>
      )
    }

    const rowElements = (rows: readonly Row[], index: number) =>
      rows.flatMap(row => {
        if (row.kind === 'task') return [taskLine(row)]
        if (row.kind === 'group') return [groupLine(row)]
        const gap =
          row.gap === null
            ? []
            : [
                <Text key={`${row.key}:gap`} wrap="truncate-end">
                  {segments(row.gap)}
                </Text>,
              ]
        return [...gap, line(row, index)]
      })

    const taskLists = (view: PanelRunView) => {
      const groupKey = `${TASKS_KEY}${view.run.run_id}`
      const groupShown = open[groupKey] ?? false
      const cards = groupShown ? todoCards(view) : []
      return (
        <Box key={`tasks-block:${view.run.run_id}`} flexDirection="column" marginTop={1} marginBottom={1}>
          <Button
            key={groupKey}
            plain
            onPress={() =>
              void act($, 'The task lists did not open', async () => {
                await update($, opened, held => ({ ...held, [groupKey]: !groupShown }))
                if (!groupShown) await refresh($, true)
              })
            }
          >
            <Text bold dimColor>
              {groupShown ? '▾ ' : '▸ '}Tasks
            </Text>
          </Button>
          {groupShown && cards.length === 0 && (
            <Text dimColor>
              {'  '}
              {todosUnread([view]) ? (problem ?? 'Reading the task lists...') : 'No agent task lists.'}
            </Text>
          )}
          {cards.map(card => {
            const key = `todo:${card.id}`
            const shown = open[key] ?? card.inProgress > 0
            return (
              <Box key={key} flexDirection="column" marginLeft={2}>
                <Button key={key} plain onPress={() => toggle(key, card.inProgress > 0)}>
                  <Text bold color={ROLE_COLOR[card.role]} wrap="truncate-end">
                    {shown ? '▾ ' : '▸ '}
                    {card.title} ● {card.inProgress} ○ {card.open} ✓ {card.done}
                  </Text>
                </Button>
                {shown &&
                  card.todos.map(todo => (
                    <Text key={`${key}:${todo.id}`} dimColor={todo.status === 'completed'} wrap="truncate-end">
                      {'  '}
                      {TODO_MARK[todo.status]} {todo.subject}
                    </Text>
                  ))}
              </Box>
            )
          })}
        </Box>
      )
    }

    const section = (view: PanelRunView, index: number) => {
      const { run, counts } = view
      const key = `run:${run.run_id}`
      const fallback = index === 0
      const shown = isOpen(key, fallback)
      const live = run.ended_at === null
      const rows = flatten(view.agents, withEnded || !live || !counts.live, key, isOpen)
      const outcome = run.outcome?.split(':')[0]?.trim()
      const tally = live
        ? `${counts.live ?? 0} live · ${counts.working ?? 0} working` +
          `${counts.parked ? ` · ${counts.parked} parked` : ''}${counts.gone ? ` · ${counts.gone} gone` : ''}` +
          `${counts.queued ? ` · ${counts.queued} queued` : ''} · ${counts.ended ?? 0} ended`
        : `${counts.ended ?? 0} agents`
      return (
        <Box key={key} flexDirection="column" borderStyle="round" borderColor={ROLE_COLOR.oracle} borderDimColor={!live} paddingX={1}>
          <Box flexDirection="row">
            <Box flexShrink={0}>
              <Button key={key} plain onPress={() => toggle(key, fallback)}>
                <Text bold color={ROLE_COLOR.oracle}>
                  {shown ? '▾ ' : '▸ '}Run {run.run_id}
                </Text>
              </Button>
            </Box>
            <Text dimColor wrap="truncate-end">
              {' '}
              · {outcome ?? run.state} · {duration(run.elapsed_s)} · {tally}
              {run.branch ? ` · ${run.branch}` : ''}
            </Text>
          </Box>
          {shown && rows.length === 0 && <Text dimColor>No live agents. Show ended to see the whole run.</Text>}
          {shown && rowElements(rows, index)}
          {shown && taskLists(view)}
          {shown && live && (view.directives ?? []).length > 0 && (
            <Box flexDirection="column">
              <Text bold dimColor>
                Your directives
              </Text>
              {[...(view.directives ?? [])].reverse().slice(0, DIRECTIVES_SHOWN).map(directive => {
                const id = `${run.run_id}:${directive.directive_id}`
                return (
                  <Box key={`directive:${id}`} flexDirection="column">
                    <Button key={`directive-open:${id}`} plain onPress={() => void act($, 'The messages did not open', async () => { await update($, panelTab, () => 'messages'); await refresh($, true) })}>
                      <Text color={directive.status === 'unread' ? WAIT_COLOR : undefined} dimColor={directive.status === 'resolved'} wrap="truncate-end">
                        ▸ {directiveLine(directive, now).replace(/\s+/g, ' ')}
                      </Text>
                    </Button>
                  </Box>
                )
              })}
            </Box>
          )}
        </Box>
      )
    }

    const waitingItems = runs.flatMap((view, i) => (asks[i] ?? []).map(item => ({ item, run: view.run.run_id })))
    const waitingOnYou = waitingItems.length > 0 && (
      <Box flexDirection="column" borderStyle="round" borderColor={ASK_COLOR} paddingX={1}>
        <Text bold color={WAIT_COLOR}>
          {WAIT_GLYPH} Waiting on you ({waitingItems.length})
        </Text>
        {waitingItems.map(({ item, run }) => askBox({ ...item, title: `${item.agent ?? `Run ${run}`} ${item.title}` }, 0))}
      </Box>
    )

    const header = (
      <Box key="panel-header" flexDirection="column" marginBottom={1}>
        {haltButtons($, elements, rowState(runs).phase, confirmStop, repo)}
        <Box flexDirection="row" gap={1}>
          {PANEL_TABS.map(item => (
            <Button
              key={`tab-${item.id}`}
              plain
              onPress={() =>
                void act($, 'The tab did not open', async () => {
                  await update($, panelTab, () => item.id)
                  if (item.id === 'settings') await loadSettings($, repo)
                  if (item.id === 'messages') await refresh($, true)
                })
              }
            >
              <Text bold={tab === item.id} inverse={tab === item.id}>
                {' '}
                {item.label}{' '}
              </Text>
            </Button>
          ))}
        </Box>
      </Box>
    )

    if (tab === 'messages') {
      const listed = runs.flatMap(view => (view.messages ?? []).map(message => ({ message, run: view.run.run_id })))
      return (
        <Box flexDirection="column">
          {header}
          {listed.length === 0 && <Text dimColor>{runs.some(view => view.messages === undefined || view.messages === null) ? 'Reading the messages...' : 'No messages yet.'}</Text>}
          {listed.map(({ message, run }, i) => {
            const id = `${run}:${message.id}`
            const full = shownDirective === id
            const flat = message.body.replace(/\s+/g, ' ').trim()
            const line = flat.length <= 80 ? flat : `${flat.slice(0, 79)}…`
            return (
              <Box key={`message:${id}`} flexDirection="column">
                {i > 0 && (
                  <Box key={`rule:${id}`}>
                    <Text dimColor wrap="truncate-end">{'─'.repeat(e.props.bodyColumns)}</Text>
                  </Box>
                )}
                <Button key={`message-open:${id}`} plain onPress={() => void act($, 'The message did not open', () => update($, openDirective, current => (current === id ? '' : id)))}>
                  <Text bold={message.unread} wrap={full ? 'wrap' : 'truncate-end'}>
                    {full ? '▾' : '▸'} {message.from} → {message.to} <Text dimColor>{new Date(message.at).toLocaleTimeString()}</Text>
                    {full ? '' : ` · ${line}`}
                  </Text>
                </Button>
                {full && <Text>{message.body}</Text>}
              </Box>
            )
          })}
        </Box>
      )
    }

    if (tab === 'help') {
      return (
        <Box flexDirection="column">
          {header}
          <Box flexDirection="column" borderStyle="round" borderColor="inactive" paddingX={1}>
            {HELP_MARKS.map(group => (
              <Box key={`help:${group.id}`} flexDirection="column">
                <Text bold>{group.title}</Text>
                {group.marks.map(item => (
                  <Box key={`help:${group.id}:${item.symbol}`} flexDirection="row">
                    <Box width={5} flexShrink={0}>
                      <Text color={item.color}>{item.symbol === '●○' ? (Math.floor(step / 2) % 2 === 1 ? '○' : '●') : item.symbol === TEST_FRAMES.join('') ? TEST_FRAMES[step % TEST_FRAMES.length] : item.symbol}</Text>
                    </Box>
                    <Box flexGrow={1} flexShrink={1}>
                      <Text dimColor>{item.meaning}</Text>
                    </Box>
                  </Box>
                ))}
              </Box>
            ))}
          </Box>
          {HELP_SECTIONS.map(part => (
            <Box key={part.title} flexDirection="column" marginTop={1}>
              <Text bold>{part.title}</Text>
              {part.lines.map((text, i) => (
                <Text key={String(i)}>{text}</Text>
              ))}
            </Box>
          ))}
        </Box>
      )
    }

    if (tab === 'settings') {
      const settings = await read($, panelSettings)
      const change = (args: string[]) => () => void act($, 'The setting did not change', () => loadSettings($, repo, args))
      const choice = (key: string, label: string, chosen: boolean, args: string[]) => (
        <Button key={key} plain onPress={change(args)}>
          <Text inverse={chosen} dimColor={!chosen}>
            {'  '}
            {label}{'  '}
          </Text>
        </Button>
      )
      const cap = settings?.parallelism_cap ?? null
      return (
        <Box flexDirection="column">
          {header}
          {failure !== '' && <Text color="error">{failure}</Text>}
          {settings === null || settings.repo !== repo ? (
            <Text dimColor>Press Settings to read {repo}/.claude/sentinel-swarm.local.md.</Text>
          ) : (
            <Box flexDirection="column">
              <Text dimColor>A parent picks a Manager, Lead, or Coder model from the ones marked.</Text>
              <Text dimColor>Changes apply from the next run.</Text>
              <Box key="cap-head" flexDirection="row" justifyContent="space-between" marginTop={1}>
                <Text bold>Sessions at once</Text>
                <Button key="cap:default" plain onPress={change(['--parallelism-cap', 'default'])}>
                  <Text inverse={settings.cap_default} dimColor={!settings.cap_default}>
                    {' '}
                    default{' '}
                  </Text>
                </Button>
              </Box>
              <Box key="cap-row" flexDirection="row" gap={1} marginBottom={1}>
                <Button key="cap:less" plain onPress={change(['--parallelism-cap', String(Math.max(1, (cap ?? 2) - 1))])}>
                  <Text inverse>{'   -   '}</Text>
                </Button>
                <Text bold>{cap ?? 'no cap'}</Text>
                <Button key="cap:more" plain onPress={change(['--parallelism-cap', String((cap ?? 0) + 1)])}>
                  <Text inverse>{'   +   '}</Text>
                </Button>
              </Box>
              {settings.roles.map(({ role, models, effort }, i) => (
                <Box key={`set:${role}`} flexDirection="column" marginTop={i === 0 ? 0 : 1}>
                  <Box key={`role-head:${role}`} flexDirection="row" justifyContent="space-between">
                    <Text bold color={ROLE_COLOR[role]}>
                      {role}
                    </Text>
                    <Button key={`set:${role}:reset`} plain onPress={change(['--role', role, '--reset'])}>
                      <Text dimColor>default</Text>
                    </Button>
                  </Box>
                  <Box key={`role-models:${role}`} flexDirection="row" flexWrap="wrap" gap={1}>
                    <Text dimColor>model </Text>
                    {settings.model_choices.map(model =>
                      choice(`set:${role}:model:${model}`, model, models.includes(model), ['--role', role, '--models', pickModel(role, models, model).join(',')]),
                    )}
                  </Box>
                  <Box key={`role-efforts:${role}`} flexDirection="row" flexWrap="wrap" gap={1}>
                    <Text dimColor>effort</Text>
                    {settings.efforts.filter(level => level !== 'default').map(level =>
                      choice(`set:${role}:effort:${level}`, level, effort === level, ['--role', role, '--effort', level]),
                    )}
                  </Box>
                </Box>
              ))}
            </Box>
          )}
        </Box>
      )
    }

    if (runs.length === 0) {
      const error = snapshot?.error === NO_LEDGER ? undefined : snapshot?.error
      const note = problem ?? error ?? (at === null ? 'Reading the ledger...' : undefined)
      return (
        <Box flexDirection="column">
          {header}
          {controls}
          {alerts}
          {howToStart}
          {note !== undefined && <Text dimColor>{note}</Text>}
        </Box>
      )
    }

    return (
      <Box flexDirection="column">
        {header}
        {controls}
        {alerts}
        {waitingOnYou}
        {howToStart}
        {runs.map(section)}
      </Box>
    )
  })
}

async function judge<E extends object, R>(
  $: EngineInterface,
  e: E,
  next: (e: E) => Promise<R>,
  event: string,
  role?: string,
): Promise<R | { deny: string }> {
  const s = await active($)
  if (s === null || (role !== undefined && s.role !== role)) return next(e)
  const { tool, tool_use_id, agentId, ...input } = e as Record<string, unknown>
  const payload = {
    ...base(s),
    ...(typeof agentId === 'string' ? { agent_id: agentId, agent_type: undefined } : {}),
    hook_event_name: 'PreToolUse',
    tool_name: tool,
    tool_input: input,
    tool_use_id,
  }
  let answer: Answer
  try {
    answer = await runHook($, s, event, payload)
  } catch (err) {
    return { deny: cannotCheck(err) }
  }
  const reason = field(answer, 'permissionDecisionReason', 'deny')
  if (reason !== undefined) return { deny: reason }
  const updated = hookOutput(answer)?.updatedInput
  if (!isRecord(updated)) return next(e)
  return next({ tool, tool_use_id, ...updated } as E)
}

function heldIn($: EngineInterface, s: SentinelSwarmSession, tool: string, input: unknown, reason: string | undefined): HoldLedger {
  return {
    open: () => post($, s, 'permission_request', { ...base(s), tool_name: tool, tool_input: input, reason }),
    wait: requestId => post($, s, 'permission_wait', { ...base(s), request_id: requestId }),
    close: (requestId, state) => post($, s, 'permission_close', { ...base(s), request_id: requestId, state }),
  }
}

async function adopt(
  $: EngineInterface,
  e: { session_id: string; transcript_path: string; cwd: string; agent_type?: string; agent_id?: string },
): Promise<SentinelSwarmSession | null> {
  // A subagent's start says nothing about the session, so it changes nothing.
  if (e.agent_id !== undefined) return null
  const role = ROLE_TYPE.exec(e.agent_type ?? '')?.[1]
  let found: SentinelSwarmSession | null =
    role !== undefined
      ? { sessionId: e.session_id, agentType: e.agent_type ?? '', role, cwd: e.cwd, transcriptPath: e.transcript_path }
      : null
  // A later start of an adopted session (after a compact or a clear) may carry no agent_type:
  // it never downgrades the session.
  const held = await active($)
  if (found === null && held !== null && held.sessionId === e.session_id) found = held
  session = found
  await $.state.set(sessionRef, found).catch(() => undefined)
  return found
}

async function active($: EngineInterface): Promise<SentinelSwarmSession | null> {
  if (session === undefined) {
    const held = await $.state.get(sessionRef).catch(() => undefined)
    if (session === undefined) session = held?.value ?? null
  }
  return session
}

function base(s: SentinelSwarmSession): Record<string, unknown> {
  return {
    session_id: s.sessionId,
    transcript_path: s.transcriptPath,
    cwd: s.cwd,
    agent_type: s.agentType,
    [TRANSPORT_KEY]: 'mod',
  }
}

async function runHook($: EngineInterface, s: SentinelSwarmSession, event: string, payload: Record<string, unknown>): Promise<Answer> {
  try {
    return await post($, s, event, payload)
  } catch {
    return viaShim($, s, event, payload)
  }
}

async function post($: EngineInterface, s: SentinelSwarmSession, event: string, payload: Record<string, unknown>): Promise<Answer> {
  const cached = endpoints.get(s.cwd)
  try {
    return await postTo($, s, event, payload, cached ?? (await readEndpoint($, s.cwd)))
  } catch (err) {
    if (cached === undefined) throw err
    // The server may have restarted: a changed port or token is tried once before the shim.
    endpoints.delete(s.cwd)
    const fresh = await readEndpoint($, s.cwd)
    if (fresh.port === cached.port && fresh.token === cached.token) throw err
    return postTo($, s, event, payload, fresh)
  }
}

async function readEndpoint($: EngineInterface, cwd: string): Promise<{ port: number; token: string }> {
  const [port, token] = await Promise.all([serverPort($, cwd), serverToken($, cwd)])
  const found = { port, token }
  endpoints.set(cwd, found)
  return found
}

async function postTo(
  $: EngineInterface,
  s: SentinelSwarmSession,
  event: string,
  payload: Record<string, unknown>,
  { port, token }: { port: number; token: string },
): Promise<Answer> {
  const answer = await within(
    $,
    SLOW_MS[event] ?? FAST_MS,
    $.http.fetch(`http://127.0.0.1:${port}/hook/${event}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
        [REPO_HEADER]: encodeURIComponent(s.cwd),
      },
      body: JSON.stringify(payload),
    }),
  )
  if (answer.status !== 200 || !(REPO_HEADER.toLowerCase() in answer.headers)) {
    throw new Error(`the ledger server answered ${answer.status}`)
  }
  return parse(answer.text)
}

async function viaShim($: EngineInterface, s: SentinelSwarmSession, event: string, payload: Record<string, unknown>): Promise<Answer> {
  let unstarted = 'no Python interpreter ran the shim'
  let failed = ''
  for (const python of PYTHONS) {
    const ran = await $.process
      .run([python, SHIM, 'hook', event], { cwd: s.cwd, stdin: JSON.stringify(payload), timeoutMs: SHIM_MS })
      .catch((err: unknown) => {
        unstarted = errorText(err)
        return undefined
      })
    if (ran === undefined) continue
    if (isStoreStub(ran)) {
      unstarted = exitText(`${python} ${SHIM}`, ran)
      continue
    }
    if (ran.exitCode === 0) return parse(ran.stdout)
    failed ||= exitText(`${python} ${SHIM}`, ran)
  }
  throw new Error(failed || unstarted)
}

async function serverPort($: EngineInterface, cwd: string): Promise<number> {
  const info: unknown = JSON.parse(await $.fs.read(`${cwd}/${RECORDS}/server.json`))
  const port = isRecord(info) ? Number(info.port) : NaN
  if (!Number.isInteger(port) || port <= 0 || port >= 65536) throw new Error('server.json names no port')
  return port
}

async function serverToken($: EngineInterface, cwd: string): Promise<string> {
  const token = (await $.fs.read(`${cwd}/${RECORDS}/http-token`)).trim()
  if (!TOKEN.test(token)) throw new Error('the ledger token is missing or malformed')
  return token
}

function within<T>($: EngineInterface, ms: number, work: Promise<T>): Promise<T> {
  let timer: { cancel: () => void } | undefined
  const late = new Promise<never>((_, reject) => {
    timer = $.clock.after(ms, () => reject(new Error(`no answer within ${ms / 1000} s`)))
  })
  return Promise.race([work, late]).finally(() => timer?.cancel())
}

function pay($: EngineInterface, s: SentinelSwarmSession): Promise<void> {
  const work = payOwed($, s).catch(() => undefined)
  paying.add(work)
  void work.finally(() => paying.delete(work))
  return work
}

async function payOwed($: EngineInterface, s: SentinelSwarmSession): Promise<void> {
  const answer = await post($, s, 'owed', base(s)).catch(() => null)
  const listed = isRecord(answer) && Array.isArray(answer.wakeups) ? (answer.wakeups as Owed[]) : []
  const owed = listed
    .map(wakeup => ({ ...wakeup, wakeup_ids: wakeup.wakeup_ids.filter(id => !sending.has(id) && !late.has(id)) }))
    .filter(wakeup => wakeup.wakeup_ids.length > 0)
  if (owed.length === 0) return
  const ids = owed.flatMap(wakeup => wakeup.wakeup_ids)
  ids.forEach(id => sending.add(id))
  try {
    const delivered = (await Promise.all(owed.map(wakeup => deliver($, s, wakeup)))).flat()
    if (delivered.length > 0) await post($, s, 'wake_sent', { ...base(s), wakeup_ids: delivered }).catch(() => null)
  } finally {
    ids.forEach(id => sending.delete(id))
  }
}

// A test run's result arrives while the session may sit idle; a plugin prompt waits for the
// running turn to end, so it never interrupts one.
function keepSelfWake($: EngineInterface): void {
  if (selfWakeTimer) return
  selfWakeTimer = true
  $.clock.every(SELF_WAKE_MS, () => void wakeSelf($))
}

async function compactIfWaiting($: EngineInterface, s: SentinelSwarmSession): Promise<void> {
  const { context } = await $.session.usage()
  if (context.tokens === undefined) return
  const answer = await post($, s, 'compact_check', { ...base(s), context_tokens: context.tokens })
  const instructions = isRecord(answer) ? answer.instructions : undefined
  if (typeof instructions !== 'string') return
  compacting = true
  try {
    await $.session.compact({ instructions })
  } finally {
    compacting = false
  }
}

async function wakeSelf($: EngineInterface): Promise<void> {
  if (compacting || !selfWakePending) return
  const s = await active($)
  if (s === null) return
  const answer = await post($, s, 'self_owed', base(s)).catch(() => null)
  if (!isRecord(answer)) return
  selfWakePending = (typeof answer.running === 'number' && answer.running > 0) || answer.poll === true
  if (typeof answer.text === 'string' && answer.text !== '') {
    userTurn = false
    await submitWithInbox($, s, answer.text)
  }
}

async function submitWithInbox($: EngineInterface, s: SentinelSwarmSession, text: string): Promise<void> {
  const taken = await post($, s, 'inbox_take', base(s)).catch(() => null)
  const claim = isRecord(taken) && typeof taken.claim === 'string' ? taken.claim : null
  const submitted = await $.prompt
    .submit({ text: claim === null ? text : withInbox(text, taken) })
    .then(() => true, () => false)
  if (claim === null) return
  await post($, s, submitted ? 'inbox_ack' : 'inbox_release', { ...base(s), claim }).catch(() => null)
}

function isOwnSend(e: { message?: unknown }): boolean {
  return typeof e.message === 'string' && sendingTexts.has(e.message)
}

async function deliver($: EngineInterface, s: SentinelSwarmSession, wakeup: Owed): Promise<number[]> {
  const to: SessionSendAddress = { sessionId: wakeup.session_id }
  for (const pause of [0, ...SEND_RETRY_MS]) {
    if (pause > 0) await $.clock.sleep(pause)
    const send = sendOwn($, to, wakeup.text)
    let timedOut = false
    const sent = await within($, SEND_MS, send).catch(() => {
      timedOut = true
      return undefined
    })
    if (sent?.isDelivered) return wakeup.wakeup_ids
    if (timedOut) {
      settleLate($, s, wakeup.wakeup_ids, send)
      return []
    }
    // A session registers 10 to 14 s after it starts; a send before that finds no live session.
    if (sent === undefined || !(NOT_YET_LIVE.test(sent.reason) || CONFIG_UNREADABLE.test(sent.reason))) return []
  }
  return []
}

// A send runs through every plugin's SendMessage hooks, so a slow hook can hold it past SEND_MS
// and it still lands. The ledger hears of it when it does; until then nothing sends it again.
function settleLate($: EngineInterface, s: SentinelSwarmSession, ids: number[], send: Promise<SessionSendResult>): void {
  ids.forEach(id => late.add(id))
  void send
    .then(sent => (sent.isDelivered ? post($, s, 'wake_sent', { ...base(s), wakeup_ids: ids }) : undefined))
    .catch(() => undefined)
    .finally(() => ids.forEach(id => late.delete(id)))
}

async function sendOwn($: EngineInterface, to: SessionSendAddress, text: string): Promise<SessionSendResult> {
  sendingTexts.set(text, (sendingTexts.get(text) ?? 0) + 1)
  try {
    return await $.session.send({ to, text })
  } finally {
    const left = (sendingTexts.get(text) ?? 1) - 1
    if (left > 0) sendingTexts.set(text, left)
    else sendingTexts.delete(text)
  }
}

function withInbox(text: string, taken: Answer): string {
  const messages = isRecord(taken) && Array.isArray(taken.messages) ? taken.messages : []
  const remaining = isRecord(taken) && typeof taken.remaining === 'number' ? taken.remaining : 0
  const rest = remaining > 0 ? ` ${remaining} more wait: call message_inbox for them.` : ''
  return (
    `${text}\n\nsentinel-swarm read your inbox with this wake-up and marked these messages read; ` +
    `do not call message_inbox for them.${rest}\nmessage_inbox() returned: ${JSON.stringify({ messages, remaining })}`
  )
}

function parse(text: string): Answer {
  if (text.trim() === '') return null
  const value: unknown = JSON.parse(text)
  return isRecord(value) ? value : null
}

function hookOutput(answer: Answer): Record<string, unknown> | undefined {
  const output = answer?.hookSpecificOutput
  return isRecord(output) ? output : undefined
}

function field(answer: Answer, name: string, decision?: string): string | undefined {
  const output = hookOutput(answer)
  if (output === undefined || (decision !== undefined && output.permissionDecision !== decision)) return undefined
  const value = output[name]
  return typeof value === 'string' ? value : decision !== undefined ? 'denied by sentinel-swarm' : undefined
}

function cannotCheck(err: unknown): string {
  return `sentinel-swarm cannot check this call: ${errorText(err)}; run /sentinel-swarm:setup`
}

function errorText(err: unknown): string {
  if (err instanceof Error) return err.message
  if (isRecord(err) && typeof err.message === 'string') return err.message
  return String(err)
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

async function openPanel($: EngineInterface, args: string): Promise<string> {
  const asked = args.trim().replace(/^["']|["']$/g, '')
  if (asked !== '') await update($, chosenRepo, () => asked)
  const repo = await repoOf($)
  const opened = await $.ui.open({ id: PANE, title: TITLE })
  void refresh($)
  return opened.isPlaced ? `Swarm panel opened on ${repo}.` : `The swarm panel waits to be placed: ${opened.reason}`
}

async function repoOf($: EngineInterface): Promise<string> {
  return (await read($, chosenRepo)) || (await $.session.cwd())
}

async function isRunning($: EngineInterface, repo: string): Promise<boolean> {
  try {
    const info: unknown = JSON.parse(await $.fs.read(`${repo}/${RECORDS}/server.json`))
    const port = isRecord(info) ? Number(info.port) : NaN
    if (!Number.isInteger(port) || port <= 0 || port >= 65536) return false
    const answer = await within($, HEALTH_MS, $.http.fetch(`http://127.0.0.1:${port}/health`))
    const health: unknown = answer.status === 200 ? JSON.parse(answer.text) : null
    return isRecord(health) && health.name === LEDGER_SERVER && samePath(String(health.repo_root ?? ''), repo)
  } catch {
    return false
  }
}

async function beatIfWorking($: EngineInterface): Promise<void> {
  const { snapshot } = await read($, fetched)
  const moving = (await read($, panelTab)) === 'help' || (snapshot !== null && liveAgents(snapshot.runs).some(agent => isWorking(agent) || isTesting(agent)))
  if (!moving) return
  if ((await $.ui.panes()).some(pane => pane.id === PANE)) await update($, beat, value => (value + 1) % 4)
}

async function refreshIfOpen($: EngineInterface): Promise<void> {
  const panes = await $.ui.panes()
  if (panes.some(pane => pane.id === PANE)) await refresh($)
}

async function act($: EngineInterface, failure: string, work: () => Promise<unknown>): Promise<void> {
  try {
    await update($, notice, () => '')
    await work()
  } catch (err) {
    const text = `${failure}: ${errorText(err)}`
    $.ui.toast(text)
    await update($, notice, () => text).catch(() => undefined)
  }
}

async function refresh($: EngineInterface, requested = false): Promise<void> {
  if (refreshing) {
    refreshAgain ||= requested
    return
  }
  refreshing = true
  try {
    const repo = await repoOf($)
    const held = await read($, fetched)
    const live = held.snapshot === null || liveAgents(held.snapshot.runs).length > 0
    const sessions = live ? await waitingSessions($).catch(() => []) : []
    const detail = await read($, openAgent)
    const query: PanelQuery = {
      waiting: sessions.flatMap(wait => [wait.sessionId, ...(wait.name ? [wait.name] : [])]),
      detail: detail.startsWith(QUEUED_KEY) ? '' : detail,
      brief: await read($, openBrief),
      todos: Object.entries(await read($, opened)).some(([key, shown]) => shown && key.startsWith(TASKS_KEY)),
      messages: (await read($, panelTab)) === 'messages',
    }
    const [snapshot, running] = await Promise.all([
      fetchSnapshot($, repo, query).catch((err: unknown) => (err instanceof Error ? err : new Error(String(err)))),
      isRunning($, repo),
    ])
    const at = new Date().toISOString()
    await update($, fetched, held =>
      snapshot instanceof Error ? { ...held, running, problem: snapshot.message, at } : { snapshot, sessions, running, problem: null, at },
    ).catch(() => undefined)
  } catch (err) {
    const at = new Date().toISOString()
    await update($, fetched, held => ({ ...held, problem: errorText(err), at })).catch(() => undefined)
  } finally {
    refreshing = false
  }
  if (refreshAgain) {
    refreshAgain = false
    await refresh($)
  }
}

async function fetchSnapshot($: EngineInterface, repo: string, query: PanelQuery): Promise<PanelSnapshot> {
  const served = await snapshotFromServer($, repo, query).catch(() => null)
  if (served !== null) return served
  const launcher = `${$.plugin.root}/mcp/launch/ledger.py`
  return JSON.parse(await launch($, launcher, ['panel', '--repo', repo, ...panelArgs(query)])) as PanelSnapshot
}

async function snapshotFromServer($: EngineInterface, repo: string, query: PanelQuery): Promise<PanelSnapshot | null> {
  const [port, token] = await Promise.all([serverPort($, repo), serverToken($, repo)])
  const answer = await within(
    $,
    PANEL_HTTP_MS,
    $.http.fetch(panelUrl(port, query), { headers: { Authorization: `Bearer ${token}`, [REPO_HEADER]: encodeURIComponent(repo) } }),
  )
  if (answer.status !== 200 || !(REPO_HEADER.toLowerCase() in answer.headers)) return null
  const document: unknown = JSON.parse(answer.text)
  return isRecord(document) && Array.isArray(document.runs) ? (document as PanelSnapshot) : null
}

async function readRow($: EngineInterface): Promise<void> {
  const root = await ledgerRoot($)
  const set = async (next: Omit<SwarmRow, 'confirmStop'>) => {
    const held = await read($, swarmRow)
    if (held.phase !== next.phase || held.open !== next.open || held.asks !== next.asks || held.agents !== next.agents || held.background !== next.background) await update($, swarmRow, row => ({ ...row, ...next }))
  }
  if (!(await $.fs.read(`${root}/${RECORDS}/hook.py`).then(() => true, () => false))) return set({ phase: 'none', open: 0, asks: 0, agents: 0, background: 0 })
  const snapshot = await fetchSnapshot($, root, { waiting: [], detail: '', brief: '', todos: false })
  await set(rowState(snapshot.runs))
  await pushNewRequests($, root, snapshot.runs)
}

// Claude Code sends this to the desktop, and to the phone while Remote Control is connected.
async function pushNewRequests($: EngineInterface, root: string, runs: readonly PanelRunView[]): Promise<void> {
  if ((await active($)) !== null) return
  const items = runs.flatMap(view => attention(view, []))
  if (items.length === 0) return
  const key = `notified:${root}`
  const held = await $.store.get(key)
  const sent = Array.isArray(held) ? held.map(String) : []
  const fresh = items.filter(item => !sent.includes(item.key))
  if (fresh.length === 0) return
  // Recorded before the send, so that a refused send does not repeat at every poll.
  await $.store.set(key, [...sent, ...fresh.map(item => item.key)].slice(-200))
  const what = fresh.length === 1 ? fresh[0]?.title : `${fresh.length} requests`
  await $.tool.call({ tool: 'PushNotification', message: `sentinel-swarm needs you: ${what}`, status: 'proactive' })
}

async function loadSettings($: EngineInterface, repo: string, change: readonly string[] = []): Promise<void> {
  const text = await launch($, `${$.plugin.root}/mcp/launch/ledger.py`, ['configure', '--repo', repo, ...change])
  const settings = JSON.parse(text) as Omit<PanelSettings, 'repo'>
  await update($, panelSettings, () => ({ ...settings, repo }))
}

// With no server a read spawns Python, so it happens once: at start, or when the server goes.
// A run changes without a server only through a command, which reads the row itself.
// Setup runs by itself on a repo that uses the plugin and that this version has not set up.
async function autoSetup($: EngineInterface): Promise<void> {
  if ((await active($)) !== null) return
  const root = await ledgerRoot($)
  const readText = (path: string) => $.fs.read(path).catch(() => undefined)
  const manifest: unknown = JSON.parse((await readText(`${$.plugin.root}/.claude-plugin/plugin.json`)) ?? 'null')
  const stamp = await readText(`${root}/${RECORDS}/setup-version`)
  if (isRecord(manifest) && stamp?.trim() === manifest.version) return
  // A repo that neither was set up nor names the plugin costs no Python process.
  const named = async () =>
    (await readText(`${root}/${RECORDS}/hook.py`)) !== undefined ||
    ((await readText(`${root}/.claude/settings.json`)) ?? '').includes('"sentinel-swarm@') ||
    ((await readText(`${root}/.claude/settings.local.json`)) ?? '').includes('"sentinel-swarm@')
  if (stamp === undefined && !(await named())) return
  const text = (await launch($, `${$.plugin.root}/mcp/launch/ledger.py`, ['setup', '--auto', '--repo', root])).trim()
  if (text === '') return
  const result: unknown = JSON.parse(text)
  if (!isRecord(result)) return
  const next = result.needs_commands === true ? ' Run /sentinel-swarm:setup to fill in the test command.' : ''
  $.ui.toast(
    result.first === true
      ? `sentinel-swarm set up this repo.${next}`
      : `sentinel-swarm updated this repo's setup. Previous role files are in ${RECORDS}/backup.${next}`,
  )
  // The row's first read ran before setup wrote the records it looks for.
  await readRow($)
}

async function pollRow($: EngineInterface): Promise<void> {
  const up = await isRunning($, await ledgerRoot($))
  const due = up || serverUp || !rowRead
  serverUp = up
  rowRead = true
  if (due) await readRow($)
}

function haltButtons(
  $: EngineInterface,
  { Box, Button, Text }: Pick<ReturnType<EngineInterface['ui']['resolve']>, 'Box' | 'Button' | 'Text'>,
  phase: SwarmRow['phase'],
  confirmStop: boolean,
  repo?: string,
) {
  if (phase === 'none' || phase === 'idle') return null
  const press = (name: HaltCommand) => () => void pressHalt($, name, repo)
  return (
    <Box flexDirection="row" gap={1}>
      <Text dimColor>{phase}</Text>
      {phase === 'running' && (
        <Button key="swarm-row-pause" onPress={press('swarm-pause')}>
          pause
        </Button>
      )}
      {phase !== 'running' && (
        <Button key="swarm-row-resume" onPress={press('swarm-resume')}>
          resume
        </Button>
      )}
      {phase !== 'stopped' && (
        <Button key="swarm-row-stop" onPress={press('swarm-stop')}>
          {confirmStop ? 'press again to stop' : 'stop'}
        </Button>
      )}
    </Box>
  )
}

// Stop takes two presses: a focused band arms digit keys for its buttons.
async function pressHalt($: EngineInterface, name: HaltCommand, repo?: string): Promise<void> {
  await act($, 'The swarm run did not change', async () => {
    if (name === 'swarm-stop' && !(await read($, swarmRow)).confirmStop) {
      await update($, swarmRow, row => ({ ...row, confirmStop: true }))
      $.clock.after(CONFIRM_MS, () => void update($, swarmRow, row => ({ ...row, confirmStop: false })).catch(() => undefined))
      return
    }
    await update($, swarmRow, row => ({ ...row, confirmStop: false }))
    $.ui.toast(await halt($, name, '', repo))
    await readRow($)
    await refresh($, true)
  })
}

// A command works from any folder of the repo, and the ledger takes the repo root.
async function ledgerRoot($: EngineInterface): Promise<string> {
  const cwd = await $.session.cwd()
  for (let dir = cwd; dir !== ''; dir = dir.slice(0, Math.max(dir.lastIndexOf('/'), dir.lastIndexOf('\\'), 0))) {
    // The server deletes server.json when it exits, so probe a file setup leaves.
    if (await $.fs.read(`${dir}/${RECORDS}/hook.py`).then(() => true, () => false)) return dir
  }
  return cwd
}

// Unlike `launch`, tries the next interpreter only when this one never ran, so a command
// that failed partway does not stop or pause a second time.
async function halt($: EngineInterface, name: HaltCommand, reason: string, repo?: string): Promise<string> {
  const { module } = HALT_COMMANDS[name]
  const args = [module, '--repo', repo ?? (await ledgerRoot($)), '--sender', 'the user']
  if (reason !== '' && module !== 'resume') args.push('--reason', reason)
  if (reason === '' && module === 'pause') args.push('--reason', 'the user paused the run')
  for (const python of LAUNCH_PYTHONS) {
    const argv = [...python, '-I', '-S', `${$.plugin.root}/mcp/launch/ledger.py`, ...args]
    const ran = await $.process.run(argv, { timeoutMs: HALT_MS }).catch(() => undefined)
    if (ran === undefined || isStoreStub(ran)) continue
    const answer = ran.stdout.trim().split('\n').pop() ?? ''
    if (answer.startsWith('{')) return haltReport(module, answer)
    return `/${name} failed: ${ran.stderr.trim() || `exit status ${ran.exitCode}`}`
  }
  return `/${name} did not run: no Python interpreter ran the ledger. Check with /sentinel-swarm:status.`
}

function haltReport(module: 'pause' | 'stop' | 'resume', answer: string): string {
  if (module === 'pause') return 'Swarm run paused. Each agent finishes its current turn, then waits. /swarm-resume continues it.'
  if (module === 'resume') return 'Swarm run resumed.'
  const parsed: unknown = JSON.parse(answer)
  const list = (key: string): string[] => (isRecord(parsed) && Array.isArray(parsed[key]) ? parsed[key].map(String) : [])
  const failed = list('failed')
  return [
    failed.length === 0 ? 'Swarm run stopped.' : 'Swarm run paused, but some sessions did NOT stop:',
    ...failed,
    ...list('stopped'),
    'Check git status before you edit: a file can be half-written. /swarm-resume continues the run.',
  ].join('\n')
}

async function launch($: EngineInterface, launcher: string, args: readonly string[]): Promise<string> {
  let unstarted = 'no Python interpreter ran the launcher'
  let failed = ''
  for (const python of LAUNCH_PYTHONS) {
    const ran = await $.process.run([...python, '-I', '-S', launcher, ...args], { timeoutMs: RUN_MS }).catch((err: unknown) => {
      unstarted = errorText(err)
      return undefined
    })
    if (ran === undefined) continue
    if (isStoreStub(ran)) {
      unstarted = exitText(python.join(' '), ran)
      continue
    }
    if (ran.exitCode !== 0) {
      failed ||= exitText(python.join(' '), ran)
      continue
    }
    return ran.stdout
  }
  throw new Error(failed || unstarted)
}

// The Windows Store's python stub runs and exits without an interpreter.
function isStoreStub(ran: { stderr: string }): boolean {
  return ran.stderr.startsWith('Python was not found')
}

function exitText(command: string, ran: { exitCode: number | null; stderr: string }): string {
  const detail = ran.stderr.trim().split('\n').pop()
  return `${command} exited with status ${ran.exitCode}${detail ? `: ${detail}` : ''}`
}

async function waitingSessions($: EngineInterface): Promise<PanelSessionWait[]> {
  const ran = await $.process.run(['claude', 'agents', '--json'], { timeoutMs: RUN_MS }).catch(() => undefined)
  return ran === undefined || ran.exitCode !== 0 ? [] : parseWaiting(ran.stdout)
}

async function keepDraft($: EngineInterface, key: string, draft: string): Promise<void> {
  await update($, answers, held => ({ ...held, [key]: { draft, note: held[key]?.note ?? null, sent: false } }))
}

async function sendReply($: EngineInterface, repo: string, directiveId: number, sender: string, text: string): Promise<void> {
  const args = ['directive', '--repo', repo, '--source', 'user_chat', '--sender', sender, '--reply-to', String(directiveId), '--', text]
  await launch($, `${$.plugin.root}/mcp/launch/ledger.py`, args)
}

async function replyTo($: EngineInterface, key: string, directiveId: number, text: string): Promise<void> {
  const note = (draft: string, line: string, sent: boolean) => update($, answers, held => ({ ...held, [key]: { draft, note: line, sent } }))
  if (text.trim() === '') {
    await act($, 'Your answer was not sent', () => note(text, `${NOT_SENT}: the answer is empty.`, false))
    return
  }
  await act($, 'Your answer was not sent', () => note(text, 'Sending...', false))
  try {
    await sendReply($, (await read($, fetched)).snapshot?.repo ?? (await repoOf($)), directiveId, 'run panel', text)
    await note('', `Sent at ${new Date().toLocaleTimeString()}. The Oracle reads it at its next step.`, true)
    $.ui.toast(`Sent your answer to directive ${directiveId}.`)
  } catch (err) {
    await note(text, `${NOT_SENT}: ${errorText(err)}`, false)
    $.ui.toast(`Your answer to directive ${directiveId} was not sent: ${errorText(err)}`)
  }
  await refresh($)
}

function copyable(item: Attention): string {
  const at = item.at === null || Number.isNaN(Date.parse(item.at)) ? '' : ` · ${new Date(item.at).toLocaleTimeString()}`
  return [`${item.title}${at}`, ...item.lines].join('\n')
}

async function copyText($: EngineInterface, directiveId: number, text: string, surface: UiCopyArgs['surface']): Promise<void> {
  const result = await $.ui.copy({ text, surface })
  if (!result.isCopied) throw new Error('no clipboard took the text')
  $.ui.toast(`Directive #${directiveId} is copied.`)
}

async function fillChat($: EngineInterface, directiveId: number, ask: string): Promise<void> {
  const draft = (await $.prompt.read()).text
  // Append, so that typing that lands after the read is kept.
  const { isFilled } = await $.prompt.fill({ text: draft.trim() === '' ? ask : `\n${ask}`, mode: 'append' })
  if (!isFilled) throw new Error('the chat box did not take the text')
  $.ui.toast(`Directive #${directiveId} is in the chat box. Press Esc to type there.`)
}

async function answerPermission($: EngineInterface, requestId: number, allow: boolean): Promise<void> {
  const repo = await repoOf($)
  const args = ['permission', '--repo', repo, '--id', String(requestId), allow ? '--allow' : '--deny']
  try {
    await launch($, `${$.plugin.root}/mcp/launch/ledger.py`, args)
    $.ui.toast(`${allow ? 'Allowed' : 'Denied'} permission request ${requestId}.`)
  } catch (err) {
    $.ui.toast(`Permission request ${requestId} was not answered: ${errorText(err)}`)
  }
  await refresh($)
}
