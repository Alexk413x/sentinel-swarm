import type { PanelAgent, PanelDirective, PanelRequest, PanelRunView, PanelSessionWait, PanelStep, PanelTask, SwarmRow } from '../types'

export const MODEL = /(opus|sonnet|haiku|fable)/i
export const SPANNING_ROLES: ReadonlySet<string> = new Set(['oracle', 'manager'])
export const ROLE_COLOR: Readonly<Record<string, string>> = {
  oracle: 'cyan',
  manager: 'green',
  lead: '#af87ff',
  coder: '#ff8700',
  driver: 'yellow',
}
export const CODE_COLOR = 'suggestion'
export const BACKGROUND_COLOR = 'suggestion'
export const TEST_FRAMES: readonly string[] = ['◐', '◓', '◑', '◒']
export const WAIT_GLYPH = '⚠'
export const WAIT_COLOR = 'warning'
export const ASK_COLOR = 'error'
export const TASK_MARK: Readonly<Record<string, readonly [string, string | undefined]>> = {
  done: ['✓', 'success'],
  active: ['●', '#5f87af'],
  problem: ['!', 'error'],
}

export type IsOpen = (key: string, fallback: boolean) => boolean
export type Segment = { text: string; color: string | undefined }
export type Span = { text: string; bold?: boolean; italic?: boolean; code?: boolean; dim?: boolean }
export type AgentRow = {
  kind: 'agent'
  key: string
  prefix: Segment[]
  gap: Segment[] | null
  agent: PanelAgent
  toggle: { open: boolean } | null
  hidden: number
  taskOpen: boolean
  followed: boolean
}
export type TaskRow = { kind: 'task'; key: string; prefix: Segment[]; task: PanelTask; open: boolean }
export type GroupRow = { kind: 'group'; key: string; prefix: Segment[]; label: string; count: number; open: boolean }
export type Row = AgentRow | TaskRow | GroupRow
export type SessionWait = PanelSessionWait
export type Attention = {
  key: string
  agent: string | null
  title: string
  lines: string[]
  where: string
  at: string | null
  directiveId: number | null
  permissionId: number | null
}
export type PanelVerdict = { decision: 'allow' | 'deny'; reason: string }
export type PanelQuery = { waiting: readonly string[]; detail: string; brief: string; todos: boolean; messages?: boolean }
export type HoldLedger = {
  open: () => Promise<Record<string, unknown> | null>
  wait: (requestId: number) => Promise<Record<string, unknown> | null>
  close: (requestId: number, state: 'expired' | 'withdrawn') => Promise<unknown>
}

export const PHASES_OPEN_MAX = 4
export const ALLOWED_REASON = 'Allowed by the user in the run panel'
export const DENIED_REASON = 'The user denied this in the run panel'
export const READING_BRIEF = 'Reading the brief...'

export function panelArgs(query: PanelQuery): string[] {
  return [
    ...query.waiting.map(wait => `--waiting=${wait}`),
    ...(query.detail !== '' ? [`--detail=${query.detail}`] : []),
    ...(query.brief !== '' ? [`--brief=${query.brief}`] : []),
    ...(query.todos ? ['--todos'] : []),
    ...(query.messages ? ['--messages'] : []),
  ]
}

export function panelUrl(port: number, query: PanelQuery): string {
  const pairs = [
    ...query.waiting.map(wait => `waiting=${encodeURIComponent(wait)}`),
    ...(query.detail !== '' ? [`detail=${encodeURIComponent(query.detail)}`] : []),
    ...(query.brief !== '' ? [`brief=${encodeURIComponent(query.brief)}`] : []),
    ...(query.todos ? ['todos=1'] : []),
    ...(query.messages ? ['messages=1'] : []),
  ]
  return `http://127.0.0.1:${port}/panel${pairs.length > 0 ? `?${pairs.join('&')}` : ''}`
}

export function isWorking(agent: PanelAgent): boolean {
  return agent.ended_at === null && !agent.queued && !agent.parked && agent.state !== 'parked' && (agent.session === 'busy' || agent.session === 'running')
}

export function isTesting(agent: PanelAgent): boolean {
  return agent.testing && agent.ended_at === null && !agent.queued && (agent.parked || agent.state === 'parked' || agent.session !== 'gone')
}

export function mark(agent: PanelAgent, waiting = false, beat = 0): [string, string | undefined] {
  if (agent.ended_at !== null) return ['·', undefined]
  if (waiting) return [WAIT_GLYPH, WAIT_COLOR]
  if (agent.queued) return ['○', undefined]
  if (isTesting(agent)) return [TEST_FRAMES[beat % TEST_FRAMES.length] ?? '◐', undefined]
  if (agent.parked || agent.state === 'parked') return ['⏸', 'warning']
  if (agent.session === 'gone') return ['✕', 'error']
  if (agent.session === 'idle') return ['○', undefined]
  return [Math.floor(beat / 2) % 2 === 1 && isWorking(agent) ? '○' : '●', undefined]
}

export function flatten(
  nodes: readonly PanelAgent[],
  withEnded: boolean,
  parentKey: string,
  isOpen: IsOpen,
  lead: readonly Segment[] = [],
  parentColor: string | undefined = undefined,
  top = true,
  spans = false,
): Row[] {
  const shown = nodes.filter(node => withEnded || visible(node))
  return shown.flatMap((agent, i) => {
    const last = !spans && i === shown.length - 1
    const color = parentColor
    const root = top && agent.role === 'oracle'
    const prefix = root ? [] : [...lead, { text: last ? '└ ' : '├ ', color }]
    const childLead = root ? [] : [...lead, { text: last ? '  ' : '│ ', color }]
    const gap = i > 0 && agent.role === 'manager' ? [...lead, { text: '│', color }] : null
    const key = `${parentKey}/${agent.name}`
    const own = ROLE_COLOR[agent.role]
    const spanning = SPANNING_ROLES.has(agent.role)
    const below = flatten(agent.children, withEnded, key, isOpen, childLead, own, false, spanning)
    const spacer = { text: spanning || below.length > 0 ? '│ ' : '  ', color: own }
    const taskRows: TaskRow[] = agent.tasks.map(task => ({
      kind: 'task',
      key: `${key}#${task.id}`,
      prefix: [...childLead, spacer],
      task,
      open: isOpen(`${key}#${task.id}`, false),
    }))
    const tasks: Row[] = root && taskRows.length > 0 ? phaseGroup(`${key}/phases`, taskRows, [...childLead, spacer], isOpen) : taskRows
    const expanded = root || isOpen(key, true)
    const toggle = root || (agent.children.length === 0 && agent.tasks.length === 0) ? null : { open: expanded }
    const agents = below.filter(row => row.kind === 'agent').length
    const section = [...tasks, ...below]
    const row: AgentRow = {
      kind: 'agent',
      key,
      prefix,
      gap,
      agent,
      toggle,
      hidden: agents,
      taskOpen: isOpen(`${key}#task`, false),
      followed: expanded && (spanning || section.length > 0),
    }
    return expanded ? [row, ...(spanning ? closeSpan(section, childLead.length) : section)] : [row]
  })
}

function phaseGroup(key: string, rows: readonly TaskRow[], prefix: Segment[], isOpen: IsOpen): Row[] {
  const open = isOpen(key, rows.length <= PHASES_OPEN_MAX)
  const group: GroupRow = { kind: 'group', key, prefix, label: 'phases not started', count: rows.length, open }
  return open ? [group, ...rows] : [group]
}

export function continuation(prefix: readonly Segment[]): Segment[] {
  return prefix.map(part => ({ ...part, text: part.text === '├ ' ? '│ ' : part.text === '└ ' ? '  ' : part.text }))
}

export function dimmed(agent: PanelAgent): boolean {
  if (isTesting(agent)) return false
  return (
    agent.queued ||
    agent.ended_at !== null ||
    agent.parked ||
    agent.state === 'released' ||
    agent.state === 'parked' ||
    agent.session === 'gone' ||
    agent.task?.state === 'approved' ||
    (agent.role === 'manager' && agent.task?.state === 'planned')
  )
}

export function taskDetail(task: PanelTask, room: number): Span[][] {
  const path = task.path === null ? [] : [...wrap([{ text: task.path, code: true }], room, ''), []]
  const body = task.brief ?? (task.has_brief ? READING_BRIEF : 'No brief recorded.')
  const lines = [...path, ...markdown(body, room, task.brief === null)]
  if (task.review !== null) {
    lines.push([])
    lines.push([{ text: `${task.review.kind} review: `, dim: true }, { text: task.review.outcome, bold: true }])
    if (task.review.notes) lines.push(...markdown(task.review.notes, room, false))
  }
  return lines
}

export function markdown(text: string, room: number, dim: boolean): Span[][] {
  const lines: Span[][] = []
  let fenced = false
  for (const raw of text.split('\n')) {
    if (/^\s*```/.test(raw)) {
      fenced = !fenced
      continue
    }
    if (fenced) {
      lines.push([{ text: raw, code: true }])
      continue
    }
    const heading = /^#{1,6}\s+(.*)$/.exec(raw)
    if (heading) {
      lines.push(...wrap(inline(heading[1] ?? '', dim).map(span => ({ ...span, bold: true })), room, ''))
      continue
    }
    const item = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/.exec(raw)
    if (item) {
      const marker = /\d/.test(item[2] ?? '') ? `${item[2]} ` : '• '
      const indent = ' '.repeat(Math.min(6, (item[1] ?? '').length))
      const hang = `${indent}${' '.repeat(marker.length)}`
      const body = wrap(inline(item[3] ?? '', dim), room - hang.length, hang)
      const first = body[0] ?? []
      lines.push([{ text: `${indent}${marker}`, dim: true }, ...first.slice(1)], ...body.slice(1))
      continue
    }
    lines.push(...wrap(inline(raw, dim), room, ''))
  }
  return lines
}

export function inline(text: string, dim: boolean): Span[] {
  const spans: Span[] = []
  const pattern = /(\*\*[^*]+\*\*|__[^_]+__|`[^`]+`|\*[^*\s][^*]*\*)/g
  let at = 0
  for (const match of text.matchAll(pattern)) {
    const token = match[0]
    const start = match.index ?? 0
    if (start > at) spans.push({ text: text.slice(at, start), dim })
    if (token.startsWith('`')) spans.push({ text: token.slice(1, -1), code: true })
    else if (token.startsWith('**') || token.startsWith('__')) spans.push({ text: token.slice(2, -2), bold: true, dim })
    else spans.push({ text: token.slice(1, -1), italic: true, dim })
    at = start + token.length
  }
  if (at < text.length) spans.push({ text: text.slice(at), dim })
  return spans
}

export function wrap(spans: readonly Span[], room: number, hang: string): Span[][] {
  const words: Span[][] = []
  let glued = false
  for (const span of spans) {
    const pieces = span.text.split(/(\s+)/)
    for (const piece of pieces) {
      if (piece === '') continue
      if (/^\s+$/.test(piece)) {
        glued = false
        continue
      }
      const part = { ...span, text: piece }
      const last = words[words.length - 1]
      if (glued && last !== undefined) last.push(part)
      else words.push([part])
      glued = true
    }
  }
  if (words.length === 0) return [[]]
  const width = (word: readonly Span[]) => word.reduce((n, part) => n + part.text.length, 0)
  const lines: Span[][] = []
  let current: Span[] = []
  let used = 0
  for (const word of words) {
    const size = width(word)
    if (used > 0 && used + 1 + size > Math.max(10, room)) {
      lines.push(current)
      current = []
      used = 0
    }
    if (used > 0) current.push({ text: ' ' })
    current.push(...word)
    used += (used > 0 ? 1 : 0) + size
  }
  lines.push(current)
  return lines.map((line, i) => (i === 0 || hang === '' ? [{ text: '' }, ...line] : [{ text: hang }, ...line]))
}

export function closeSpan(rows: readonly Row[], column: number): Row[] {
  const end = rows[rows.length - 1]
  if (end === undefined || end.prefix[column] === undefined) return [...rows]
  const prefix = end.prefix.map((segment, i) => (i === column ? { ...segment, text: '└ ' } : segment))
  return [...rows.slice(0, -1), { ...end, prefix }]
}

export function sectionKeys(runs: readonly PanelRunView[]): string[] {
  const walk = (nodes: readonly PanelAgent[], parent: string): string[] =>
    nodes.flatMap(node => {
      const key = `${parent}/${node.name}`
      const below = walk(node.children, key)
      if (node.role === 'oracle') return node.tasks.length > 0 ? [`${key}/phases`, ...below] : below
      return node.children.length === 0 && node.tasks.length === 0 ? below : [key, ...below]
    })
  return runs.flatMap(view => [`run:${view.run.run_id}`, ...walk(view.agents, `run:${view.run.run_id}`)])
}

export function visible(node: PanelAgent): boolean {
  return node.ended_at === null || node.children.some(visible)
}

export function duration(seconds: number | null): string {
  if (seconds === null) return '-'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  return h > 0 ? `${h}h ${m}m` : `${m}m ${seconds % 60}s`
}

export const NO_LEDGER = 'no ledger'

export function startHint(runs: readonly PanelRunView[], running: boolean): readonly string[] {
  if (running) return []
  const newest = runs[0]
  const start = 'To start a run, run /sentinel-swarm:run with a PRD.'
  if (newest === undefined) return ['No swarm has run in this repo.', 'To prepare the repo, run /sentinel-swarm:setup.', start]
  if (newest.run.ended_at === null) {
    return [
      `No run is active. Run ${newest.run.run_id} stopped before it finished.`,
      'To continue it, run /sentinel-swarm:resume.',
      start,
    ]
  }
  return ['No run is active.', start]
}

export function samePath(a: string, b: string): boolean {
  const norm = (p: string) => p.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase()
  return norm(a) === norm(b)
}

export function parseWaiting(stdout: string): SessionWait[] {
  let listing: unknown
  try {
    listing = JSON.parse(stdout)
  } catch {
    return []
  }
  if (!Array.isArray(listing)) return []
  return listing.flatMap(entry => {
    if (typeof entry !== 'object' || entry === null) return []
    const { sessionId, name, status, state, waitingFor } = entry as Record<string, unknown>
    if (typeof sessionId !== 'string') return []
    const held = [status, state].find(value => value === 'waiting' || value === 'blocked')
    if (held === undefined && typeof waitingFor !== 'string') return []
    return [{ sessionId, name: typeof name === 'string' ? name : '', waitingFor: typeof waitingFor === 'string' ? waitingFor : (held ?? 'waiting') }]
  })
}

export function liveAgents(views: readonly PanelRunView[]): PanelAgent[] {
  const walk = (nodes: readonly PanelAgent[]): PanelAgent[] =>
    nodes.flatMap(node => [...(node.ended_at === null && !node.queued ? [node] : []), ...walk(node.children)])
  return views.filter(view => view.run.ended_at === null).flatMap(view => walk(view.agents))
}

export type SwarmAgent = { session_id: string; name: string; role: string; run_id: number; ended: boolean }
export type SwarmSummary = { tasks: { open: number; done: number }; agents: SwarmAgent[] }

export function swarmSummary(views: readonly PanelRunView[]): SwarmSummary {
  const statuses = new Map<string, PanelTask['status']>()
  const agents: SwarmAgent[] = []
  const walk = (run: number, nodes: readonly PanelAgent[]): void => {
    for (const node of nodes) {
      if (node.agent_id !== null) {
        agents.push({ session_id: node.agent_id, name: node.name, role: node.role, run_id: run, ended: node.ended_at !== null })
      }
      for (const item of [...(node.task ? [node.task] : []), ...node.tasks]) {
        if (!item.id.startsWith('run:')) statuses.set(item.id, item.status)
      }
      walk(run, node.children)
    }
  }
  for (const view of views) if (view.run.ended_at === null) walk(view.run.run_id, view.agents)
  const done = [...statuses.values()].filter(status => status === 'done').length
  return { tasks: { open: statuses.size - done, done }, agents }
}

export function waitOf<W extends SessionWait>(agent: PanelAgent, waits: readonly W[]): W | undefined {
  return waits.find(wait => wait.sessionId === agent.agent_id || (agent.session_name !== null && wait.name === agent.session_name))
}

export function requestLines(request: PanelRequest): string[] {
  if (request.kind === 'tool') return [`${request.tool}: ${request.input}`]
  return request.questions.flatMap(q => [q.question, ...q.options.map(option => `  • ${option}`)])
}

const WAIT_TITLE: Readonly<Record<string, string>> = {
  'permission prompt': 'waits on a permission prompt',
  'input needed': 'waits for your answer',
  blocked: 'is blocked on you',
}

export function attention(view: PanelRunView, sessions: readonly PanelSessionWait[]): Attention[] {
  if (view.run.ended_at !== null) return []
  const run = view.run.run_id
  const agents = liveAgents([view])
  const items: Attention[] = []
  const waiting = new Set<string>()
  for (const agent of agents) {
    const wait = waitOf(agent, sessions)
    // Claude Code also shows waiting or blocked for a session that ended its turn on a work
    // blocker; only a pending request is something the user can answer.
    if (wait === undefined || agent.request === null) continue
    waiting.add(agent.name)
    items.push({
      key: `wait:${run}:${agent.name}`,
      agent: agent.name,
      title: WAIT_TITLE[wait.waitingFor] ?? `waits: ${wait.waitingFor}`,
      lines: requestLines(agent.request),
      where: `Answer it in agent view (claude agents), on session ${wait.name || agent.name}.`,
      at: null,
      directiveId: null,
      permissionId: null,
    })
  }
  const asked = view.waiting ?? { questions: [], findings: [], paused: null, permissions: [] }
  for (const p of asked.permissions) {
    const agent = agents.some(a => a.name === p.agent) ? p.agent : null
    if (agent !== null) waiting.add(agent)
    items.push({
      key: `permission:${run}:${p.request_id}`,
      agent,
      title: `asks to run ${p.tool} (permission request ${p.request_id})`,
      lines: [`${p.tool}: ${p.summary}`, ...(p.reason ? [p.reason] : [])],
      where: `Answer by ${new Date(p.expires_at).toLocaleTimeString()}, or in agent view after.`,
      at: p.asked_at,
      directiveId: null,
      permissionId: p.request_id,
    })
  }
  const oracle = agents.find(agent => agent.role === 'oracle')?.name ?? null
  for (const q of [...asked.questions].reverse()) {
    items.push({
      key: `question:${run}:${q.directive_id}`,
      agent: oracle,
      title: `asks you (directive ${q.directive_id})`,
      lines: q.question.split('\n'),
      where: '',
      at: q.asked_at,
      directiveId: q.directive_id,
      permissionId: null,
    })
  }
  for (const f of asked.findings) {
    if (f.kind === 'needs_user' && f.agent !== null && waiting.has(f.agent)) continue
    const stalled = f.kind === 'run_stalled'
    const agent = !stalled && agents.some(a => a.name === f.agent) ? f.agent : null
    items.push({
      key: `finding:${run}:${f.finding_id}`,
      agent,
      title: stalled ? 'the run has stalled' : `${f.agent ?? 'a session'} needs you`,
      lines: f.detail.split('\n'),
      where: stalled ? 'Check it with /sentinel-swarm:status, then message the Oracle.' : 'Answer it in agent view (claude agents).',
      at: f.since,
      directiveId: null,
      permissionId: null,
    })
  }
  if (asked.paused !== null) {
    items.push({
      key: `paused:${run}`,
      agent: null,
      title: 'the run is paused',
      lines: asked.paused.split('\n'),
      where: 'Fix the cause, then message the Oracle in agent view or run /sentinel-swarm:resume.',
      at: null,
      directiveId: null,
      permissionId: null,
    })
  }
  return items
}

export async function holdForPanel<V>(ledger: HoldLedger, verdict: V, signal: AbortSignal): Promise<V | PanelVerdict> {
  const opened = await ledger.open().catch(() => null)
  const id = opened?.request_id
  const hold = Number(opened?.hold_seconds)
  const wait = Number(opened?.wait_seconds)
  if (typeof id !== 'number' || !(hold > 0) || !(wait > 0)) return verdict
  const aborted = new Promise<'aborted'>(resolve => {
    if (signal.aborted) resolve('aborted')
    else signal.addEventListener('abort', () => resolve('aborted'), { once: true })
  })
  const answered = await pollAnswer(ledger, id, Math.ceil(hold / wait) + 1, aborted).catch(() => null)
  if (answered === 'aborted') {
    await ledger.close(id, 'withdrawn').catch(() => undefined)
    return verdict
  }
  if (answered !== null) return answered
  await ledger.close(id, 'expired').catch(() => undefined)
  return verdict
}

async function pollAnswer(ledger: HoldLedger, id: number, polls: number, aborted: Promise<'aborted'>): Promise<PanelVerdict | 'aborted' | null> {
  for (let poll = 0; poll < polls; poll++) {
    const answer = await Promise.race([ledger.wait(id), aborted])
    if (answer === 'aborted') return answer
    const state = answer?.state
    if (state === 'allowed') return { decision: 'allow', reason: ALLOWED_REASON }
    if (state === 'denied') {
      const note = typeof answer?.note === 'string' ? answer.note.trim() : ''
      return { decision: 'deny', reason: note === '' ? DENIED_REASON : `${DENIED_REASON}: ${note}` }
    }
    if (state !== 'open') return null
  }
  return null
}

const STEP_MARK: Readonly<Record<PanelStep['kind'], string>> = { say: '›', tool: '▸', error: '✕' }

export function ago(stamp: string | null, now: number): string {
  if (stamp === null) return 'never'
  const seconds = Math.max(0, Math.round((now - Date.parse(stamp)) / 1000))
  if (Number.isNaN(seconds)) return stamp
  return seconds < 60 ? `${seconds}s ago` : `${duration(seconds)} ago`
}

const DIRECTIVE_TEXT_MAX = 40

export function directiveLine(directive: PanelDirective, now: number): string {
  const when = ago(directive.at, now)
  const state = {
    unread: `unread, sent ${when}`,
    seen: `seen ${when}`,
    queued: `queued ${when}`,
    needs_user: 'waits on your answer',
    resolved: `${directive.outcome ?? 'answered'} ${when}`,
  }[directive.status]
  const body = directive.body.replace(/\s+/g, ' ').trim()
  const text = body.length <= DIRECTIVE_TEXT_MAX ? body : `${body.slice(0, DIRECTIVE_TEXT_MAX - 1)}…`
  return `#${directive.directive_id} ${state}${directive.note ? `: ${directive.note}` : ''} · ${text}`
}

const CLAUDE_ID = /(?:^|[./:])claude-(opus|sonnet|haiku|fable|mythos)-\d/i

export function modelLabel(model: string | null | undefined): string {
  if (!model) return 'model pending'
  return CLAUDE_ID.exec(model)?.[1]?.toLowerCase() ?? model
}

export function agentFacts(agent: PanelAgent, now: number): string[] {
  const model = modelLabel(agent.model)
  const session = agent.queued ? 'queued' : agent.parked ? 'parked' : (agent.session ?? 'ended')
  const work = [agent.phase, agent.module, agent.file].filter(part => part !== null).join(' › ')
  const facts = [
    `${agent.role} · ${model}${agent.effort ? ` · ${agent.effort} effort` : ''}`,
    `ledger ${agent.state} · session ${session}${agent.session_name ? ` (${agent.session_name})` : ''}`,
    `doing: ${agent.activity ?? 'nothing recorded'} · last heartbeat ${ago(agent.heartbeat_at, now)}`,
  ]
  if (work !== '') facts.push(`works on ${work}`)
  if (agent.unread > 0 || agent.owed > 0) facts.push(`${agent.unread} unread · ${agent.owed} wake-up(s) owed`)
  if (agent.park_reason) facts.push(`parked: ${agent.park_reason}`)
  if (agent.ended_at !== null) facts.push(`ended ${ago(agent.ended_at, now)}${agent.end_reason ? `: ${agent.end_reason}` : ''}`)
  return facts
}

export function stepLines(steps: readonly PanelStep[] | null, now: number): string[] {
  if (steps === null) return ['Reading its transcript...']
  if (steps.length === 0) return ['No steps recorded in its transcript yet.']
  return steps.map(step => `${STEP_MARK[step.kind]} ${step.text}${step.at === null ? '' : `  · ${ago(step.at, now)}`}`)
}

export function openHint(agent: PanelAgent): string {
  const name = agent.session_name ?? agent.name
  return `To talk to it, run claude agents and open ${name}.`
}

export const USER_STOPPED = 'the user stopped the run'

export function rowState(views: readonly PanelRunView[]): Omit<SwarmRow, 'confirmStop'> {
  const live = views.find(view => view.run.ended_at === null)
  if (live === undefined) return { phase: 'idle', open: 0, asks: 0, agents: 0, background: 0 }
  const open = swarmSummary(views).tasks.open
  const asks = attention(live, []).length
  const running = liveAgents([live])
  const totals = {
    open,
    asks,
    agents: running.filter(agent => isWorking(agent) || isTesting(agent)).length,
    background: running.reduce((sum, agent) => sum + agent.background, 0),
  }
  if (live.run.state !== 'paused') return { phase: 'running', ...totals }
  const stopped = running.some(agent => agent.park_reason === USER_STOPPED)
  return { phase: stopped ? 'stopped' : 'paused', ...totals }
}

export const TODO_MARK: Readonly<Record<PanelTodo['status'], string>> = { pending: '○', in_progress: '●', completed: '✓' }

export type TodoCard = {
  id: string
  title: string
  role: string
  open: number
  inProgress: number
  done: number
  todos: readonly PanelTodo[]
}

export function todosUnread(views: readonly PanelRunView[]): boolean {
  const unread = (nodes: readonly PanelAgent[]): boolean => nodes.some(node => node.todos === null || unread(node.children))
  return views.some(view => unread(view.agents))
}

export function todoCards(view: PanelRunView): TodoCard[] {
  const cards: TodoCard[] = []
  const walk = (nodes: readonly PanelAgent[]): void => {
    for (const node of nodes) {
      const todos = node.todos ?? []
      if (node.agent_id !== null && todos.length > 0) {
        const count = (status: PanelTodo['status']) => todos.filter(todo => todo.status === status).length
        cards.push({
          id: node.agent_id,
          title: `${node.role} ${node.name}`,
          role: node.role,
          open: count('pending'),
          inProgress: count('in_progress'),
          done: count('completed'),
          todos,
        })
      }
      walk(node.children)
    }
  }
  walk(view.agents)
  return cards.sort((a, b) => Number(b.inProgress > 0) - Number(a.inProgress > 0))
}

// drive_request runs the Driver on its first model, and the Oracle starts on one.
export const SINGLE_MODEL_ROLES: ReadonlySet<string> = new Set(['oracle', 'driver'])

export function pickModel(role: string, approved: readonly string[], model: string): string[] {
  if (SINGLE_MODEL_ROLES.has(role)) return [model]
  if (!approved.includes(model)) return [...approved, model]
  return approved.length > 1 ? approved.filter(name => name !== model) : [...approved]
}

export type HelpMark = { symbol: string; meaning: string; color?: string }

export const HELP_MARKS: readonly { id: string; title: string; marks: readonly HelpMark[] }[] = [
  {
    id: 'agent',
    title: 'Agent marks',
    marks: [
      { symbol: '●○', meaning: 'working: the circle swaps every second' },
      { symbol: '○', meaning: 'idle, or queued and not started' },
      { symbol: TEST_FRAMES.join(''), meaning: 'a test run is in progress: the half circle turns' },
      { symbol: '⏸', meaning: 'parked', color: 'warning' },
      { symbol: '✕', meaning: 'its session is gone', color: 'error' },
      { symbol: '·', meaning: 'ended' },
      { symbol: WAIT_GLYPH, meaning: 'waiting on you', color: WAIT_COLOR },
    ],
  },
  {
    id: 'work',
    title: 'Work marks (phases, modules, files)',
    marks: [
      { symbol: '○', meaning: 'waiting: nothing has started' },
      { symbol: '●', meaning: 'in progress', color: TASK_MARK.active?.[1] },
      { symbol: '✓', meaning: 'done', color: TASK_MARK.done?.[1] },
      { symbol: '!', meaning: 'incomplete: the file did not finish', color: TASK_MARK.problem?.[1] },
    ],
  },
  {
    id: 'row',
    title: 'Beside an agent',
    marks: [
      { symbol: '(3)', meaning: 'agents under it in the tree' },
      { symbol: '2', meaning: "background tasks its session runs, such as shells and monitors. The ledger's test runs do not count.", color: BACKGROUND_COLOR },
      { symbol: '✉', meaning: 'unread messages' },
      { symbol: '↯', meaning: 'wake-ups for it that are not sent yet' },
      { symbol: '▾▸', meaning: 'press to fold or unfold' },
    ],
  },
]

export const HELP_SECTIONS: readonly { title: string; lines: readonly string[] }[] = [
  {
    title: 'Reading the tree',
    lines: [
      'A row is dimmed: ended or not started.',
      'Press a name for its card, or a task for its brief.',
    ],
  },
  {
    title: 'Answering',
    lines: [
      "The Oracle's question: type in its field under Waiting on you and press Enter. Example: use main.",
      'Press its title to collapse or open its description, and Copy takes the text. On the Agent row, Read → puts "Read Directive #7 " in the chat box and Fix → puts "Read Directive #7 and solve the issue there". None of them sends it: press Esc, add what you want, then send.',
      'A permission request: press Allow or Deny before the time shown. After that time, answer it in agent view (claude agents).',
    ],
  },
  {
    title: 'Halting a run',
    lines: [
      'pause: each agent finishes its turn, then waits.',
      'stop: ends every swarm session at once. It takes two presses within 5 seconds.',
      'resume: continues a paused or stopped run.',
      'Example: /swarm-pause does what the pause button does.',
    ],
  },
  {
    title: 'When you are elsewhere',
    lines: [
      `${WAIT_GLYPH} needs you, on the row above the prompt, opens this pane on the Run tab.`,
      'Each new item also sends one Claude Code push notification, while a session that is not a swarm agent is open in the repo. Claude Code skips it while you are at the terminal, and reaches your phone while Remote Control is connected.',
    ],
  },
]
