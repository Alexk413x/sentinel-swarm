import type { On, SessionSendResult } from 'claude-code'
import { describe, expect, mock, test, type Engine } from 'claude-code/testing'

import { ALLOWED_REASON, DENIED_REASON, agentFacts, attention, dimmed, directiveLine, flatten, holdForPanel, mark, panelArgs, parseWaiting, modelLabel, startHint, stepLines, taskDetail } from './panel'
import type { PanelAgent, PanelDirective, PanelPermission, PanelRequest, PanelRunView, PanelSessionWait, PanelSnapshot, PanelTask } from '../types'

// The test engine resolves a path on the host system before the fs handlers below receive it:
// '/host' gains the current drive on Windows, and a drive-letter path is relative elsewhere.
// So the fake root has no drive, and the handlers compare paths without one.
const CWD = '/host'
const hostPath = (path: string) => path.replace(/\\/g, '/').replace(/^[A-Za-z]:/, '')
const TOKEN = 'a'.repeat(40)
const RAN_OK = { stderr: '', isStdoutTruncated: false, isStderrTruncated: false }

type Options = {
  answers?: Record<string, unknown | ((body: Record<string, unknown>) => unknown)>
  serverDown?: boolean
  shim?: { exitCode: number; stdout: string; stderr?: string }
  missing?: string
  stub?: string
  send?: (to: string) => SessionSendResult | Promise<SessionSendResult>
  consume?: boolean
  sendAsTool?: boolean
}

function world(on: On, options: Options = {}) {
  const posts: { event: string; body: Record<string, unknown> }[] = []
  const urls: string[] = []
  const sends: { to: string; text: string }[] = []
  const shims: string[][] = []
  const writes: Record<string, unknown>[] = []
  const ledger: Record<string, unknown>[] = []
  const clock = mock.clock(on, { now: 1_000 })
  on('fs.read', (_$, e) => {
    const path = hostPath(e.path)
    if (path === `${CWD}/.sentinel-swarm/server.json`) return { value: JSON.stringify({ port: 47999 }) }
    if (path === `${CWD}/.sentinel-swarm/http-token`) return { value: `${TOKEN}\n` }
    if (path === `${CWD}/.sentinel-swarm/hook.py`) return { value: '' }
    throw new Error(`ENOENT: ${e.path}`)
  })
  on('http.fetch', (_$, e) => {
    if (options.serverDown) throw new Error('connection refused')
    urls.push(e.url)
    const event = e.url.split('/hook/')[1] ?? ''
    const body = JSON.parse(e.init?.body ?? '{}') as Record<string, unknown>
    posts.push({ event, body })
    const given = options.answers?.[event]
    const answer = typeof given === 'function' ? given(body) : given
    const text = answer === undefined ? '' : JSON.stringify(answer)
    return { value: { status: 200, ok: true, headers: { 'x-sentinel-swarm-repo': encodeURIComponent(CWD) }, text } }
  })
  on('process.run', (_$, e) => {
    shims.push([...e.argv])
    if (e.argv[0] === options.missing) throw new Error('not installed')
    if (e.argv[0] === options.stub) return { value: { ...RAN_OK, exitCode: 9009, stdout: '', stderr: 'Python was not found; run without arguments to install from the Microsoft Store' } }
    const ran = options.shim ?? { exitCode: 1, stdout: '' }
    return { value: { ...RAN_OK, ...ran } }
  })
  on('session.send', async ($, e): Promise<SessionSendResult> => {
    sends.push({ to: typeof e.to === 'string' ? e.to : JSON.stringify(e.to), text: e.text })
    if (options.sendAsTool && typeof e.to !== 'string' && 'sessionId' in e.to) {
      const ran = await $.tool.call({ tool: 'SendMessage', to: 'uds:cc-msg-1', message: e.text, tool_use_id: 'toolu_plugin_1' } as never)
      if ('deny' in ran) return { isDelivered: false, reason: String(ran.deny) }
    }
    return (await options.send?.(e.to)) ?? { isDelivered: true }
  })
  on('session.receive', (_$, e) => (options.consume ? { consumed: 'muted' } : { text: e.text }))
  on('classic.SessionStart', () => ({}))
  on('classic.PostToolUse', () => ({}))
  on('classic.Stop', () => ({}))
  on('tool.call', { tool: 'Write' }, (_$, e) => {
    writes.push({ ...e })
    return { result: { type: 'create', filePath: e.file_path, content: e.content, structuredPatch: [] } } as never
  })
  on('tool.call', { tool: 'SendMessage' }, () => ({ result: { success: true } }) as never)
  on('tool.call', { tool: /^mcp__swarm-ledger__/ }, (_$, e) => {
    ledger.push({ ...e })
    return { result: { content: [{ type: 'text', text: '{}' }] } } as never
  })
  return { clock, urls, posts, sends, shims, writes, ledger, events: () => posts.map(p => p.event) }
}

async function start($: Engine, agentType = 'swarm-lead', sessionId = 'sess-lead') {
  return $.classic.SessionStart({ source: 'startup', agent_type: agentType, session_id: sessionId, cwd: CWD, transcript_path: 't.jsonl' } as never)
}

const DENY = (reason: string) => ({ hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: reason } })

describe('which sessions the mod acts in', () => {
  test('a session that is not a swarm role posts nothing and its tools run', async ($, on) => {
    const w = world(on, { answers: { pre_write: DENY('no') } })
    await start($, 'general-purpose', 'sess-user')
    await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    await $.classic.Stop({ stop_hook_active: false } as never)
    expect(w.posts).toEqual([])
    expect(w.writes.length).toBe(1)
  })
})

describe('the tools registered at session start', () => {
  async function registered($: Engine, on: On, agentType: string) {
    const names: string[] = []
    on('session.cwd', () => ({ value: CWD }))
    on('session.start', (_$, e) => ({ cwd: e.cwd }))
    on('command.register', () => ({ value: undefined }))
    on('tool.register', (_$, e) => {
      names.push(e.name)
      return { value: undefined }
    })
    world(on)
    await start($, agentType)
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    return names
  }

  test('a swarm role session registers only the tool its role can call', async ($, on) => {
    expect(await registered($, on, 'swarm-lead')).toEqual(['swarm_control'])
  })

  test('any other session registers all three', async ($, on) => {
    expect(await registered($, on, 'general-purpose')).toEqual(['swarm_control', 'open_panel', 'swarm_status'])
  })
})

describe('a session.start that overlaps classic.SessionStart', () => {
  test('a state read that began before the role was adopted does not clear it', async ($, on) => {
    let release: () => void = () => undefined
    const adopting = new Promise<void>(resolve => {
      release = resolve
    })
    let reads = 0
    on('session.cwd', () => ({ value: CWD }))
    on('session.start', (_$, e) => ({ cwd: e.cwd }))
    on('command.register', () => ({ value: undefined }))
    on('tool.register', async (_$, e) => {
      if (e.name === 'swarm_control') await adopting
      return { value: undefined }
    })
    on('state.get', async (_$, e, next) => {
      reads += 1
      const first = reads === 1
      const held = await next(e)
      if (first) {
        release()
        for (let i = 0; i < 200 && reads < 2; i += 1) await Promise.resolve()
      }
      return held
    })
    world(on)
    const starting = $.session.start({ cwd: CWD, source: 'startup' } as never)
    for (let i = 0; i < 50; i += 1) await Promise.resolve()
    await Promise.all([starting, start($)])
    expect(reads).toBeGreaterThan(1)
    const asked = await $.classic.Elicitation({ mcp_server_name: 'other', message: 'Approve?', mode: 'form', requested_schema: {} } as never).catch(String)
    expect(JSON.stringify(asked)).toContain('refuses an MCP elicitation')
  })
})

describe('an MCP elicitation', () => {
  const ASKED = { mcp_server_name: 'other', message: 'Approve?', mode: 'form', requested_schema: {} } as never

  test('is refused in a swarm role session, with the ledger tools named', async ($, on) => {
    const w = world(on)
    const shown: string[] = []
    on('classic.Elicitation', (_$, e) => {
      shown.push(e.message)
      return {}
    })
    await start($)
    const posted = w.posts.length
    const result = await $.classic.Elicitation(ASKED)
    expect(result.block).toContain('sentinel-swarm refuses an MCP elicitation')
    expect(result.block).toContain('message_post')
    expect(shown).toEqual([])
    expect(w.posts.length).toBe(posted)
  })

  test('reaches the user in a session that is not a swarm role', async ($, on) => {
    const w = world(on)
    const shown: string[] = []
    on('classic.Elicitation', (_$, e) => {
      shown.push(e.message)
      return {}
    })
    await start($, 'general-purpose', 'sess-user')
    const result = await $.classic.Elicitation(ASKED)
    expect(result.block).toBeUndefined()
    expect(shown).toEqual(['Approve?'])
    expect(w.posts).toEqual([])
  })
})

describe('a later SessionStart', () => {
  test('without an agent_type does not switch the gates off in an adopted session', async ($, on) => {
    const w = world(on, { answers: { pre_write: DENY('no') } })
    await start($)
    await $.classic.SessionStart({ source: 'compact', session_id: 'sess-lead', cwd: CWD, transcript_path: 't.jsonl' } as never)
    const result = await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(JSON.stringify(result)).toContain('no')
    expect(w.writes).toEqual([])
  })

  test('from a subagent changes nothing and posts nothing', async ($, on) => {
    const w = world(on, { answers: { pre_write: DENY('no') } })
    await start($)
    const before = w.posts.length
    await $.classic.SessionStart({ source: 'startup', session_id: 'sess-lead', agent_id: 'sub-1', agent_type: 'swarm-coder', cwd: CWD, transcript_path: 't.jsonl' } as never)
    expect(w.posts.length).toBe(before)
    const result = await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(JSON.stringify(result)).toContain('no')
  })

  test('from another session without a role ends the adoption', async ($, on) => {
    const w = world(on, { answers: { pre_write: DENY('no') } })
    await start($)
    await $.classic.SessionStart({ source: 'startup', session_id: 'sess-other', cwd: CWD, transcript_path: 't.jsonl' } as never)
    await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(w.writes.length).toBe(1)
  })
})

describe('the ledger server endpoint', () => {
  test('is read once, and again after a failed post finds the server on a new port', async ($, on) => {
    const reads: string[] = []
    const urls: string[] = []
    let port = 47999
    on('fs.read', (_$, e) => {
      const path = hostPath(e.path)
      reads.push(path)
      if (path === `${CWD}/.sentinel-swarm/server.json`) return { value: JSON.stringify({ port }) }
      if (path === `${CWD}/.sentinel-swarm/http-token`) return { value: `${TOKEN}\n` }
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('http.fetch', (_$, e) => {
      urls.push(e.url)
      if (!e.url.includes(`:${port}/`)) throw new Error('connection refused')
      return { value: { status: 200, ok: true, headers: { 'x-sentinel-swarm-repo': encodeURIComponent(CWD) }, text: '' } }
    })
    on('process.run', () => ({ value: { ...RAN_OK, exitCode: 1, stdout: '' } }))
    on('classic.SessionStart', () => ({}))
    on('classic.PreCompact', () => ({}))
    await start($)
    await $.classic.PreCompact({} as never)
    await $.classic.PreCompact({} as never)
    expect(reads.filter(path => path.endsWith('server.json')).length).toBe(1)
    port = 48123
    await $.classic.PreCompact({} as never)
    expect(urls[urls.length - 1]).toBe('http://127.0.0.1:48123/hook/pre_compact')
    expect(reads.filter(path => path.endsWith('server.json')).length).toBe(2)
    await $.classic.PreCompact({} as never)
    expect(reads.filter(path => path.endsWith('server.json')).length).toBe(2)
  })
})

describe('gates', () => {
  test('a ledger deny stops the tool and names the reason', async ($, on) => {
    const w = world(on, { answers: { pre_write: DENY('only a Coder writes project files') } })
    await start($)
    const result = await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(JSON.stringify(result)).toContain('only a Coder writes project files')
    expect(w.writes).toEqual([])
    const post = w.posts.find(p => p.event === 'pre_write')
    expect(post?.body).toMatchObject({
      session_id: 'sess-lead',
      agent_type: 'swarm-lead',
      tool_name: 'Write',
      tool_input: { file_path: 'a.txt', content: 'x' },
      sentinel_swarm_transport: 'mod',
    })
  })

  test("the Oracle's AskUserQuestion goes through pre_ask, whose deny names user_ask", async ($, on) => {
    const w = world(on, { answers: { pre_ask: DENY('this is a background session; ask with user_ask(question)') } })
    let asked = 0
    on('tool.call', { tool: 'AskUserQuestion' }, () => {
      asked += 1
      return { result: { answers: {} } } as never
    })
    await start($, 'swarm-oracle', 'sess-oracle')
    const result = await $.tool.call({ tool: 'AskUserQuestion', questions: [{ question: 'Which DB?' }] } as never)
    expect(JSON.stringify(result)).toContain('user_ask(question)')
    expect(asked).toBe(0)
    expect(w.events()).toContain('pre_ask')
  })

  test('an allow lets the tool run', async ($, on) => {
    const w = world(on)
    await start($)
    await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(w.writes.length).toBe(1)
  })

  test('pre_write replaces the written content through the updated input', async ($, on) => {
    const expanded = { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: { file_path: 'a.txt', content: 'the draft text' } } }
    const w = world(on, { answers: { pre_write: expanded } })
    await start($, 'swarm-coder', 'sess-coder')
    await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'draft:1' })
    expect(w.writes[0]).toMatchObject({ file_path: 'a.txt', content: 'the draft text' })
  })

  test('pre_ledger stamps agent_id through the updated input', async ($, on) => {
    const stamped = { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'allow', updatedInput: { caller: 'lead', agent_id: 'sess-lead' } } }
    const w = world(on, { answers: { pre_ledger: stamped } })
    await start($)
    await $.tool.call({ tool: 'mcp__swarm-ledger__run_status', caller: 'lead', agent_id: 'forged' } as never)
    expect(w.ledger[0]).toMatchObject({ caller: 'lead', agent_id: 'sess-lead' })
  })

  test('with the server down the shim decides', async ($, on) => {
    const w = world(on, { serverDown: true, shim: { exitCode: 0, stdout: JSON.stringify(DENY('shim says no')) } })
    await start($)
    const result = await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(JSON.stringify(result)).toContain('shim says no')
    expect(w.shims[w.shims.length - 1]).toEqual(['python3', '.sentinel-swarm/hook.py', 'hook', 'pre_write'])
    expect(w.writes).toEqual([])
  })

  test('a gate fails closed when neither the server nor the shim answers', async ($, on) => {
    const w = world(on, { serverDown: true })
    await start($)
    const result = await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' })
    expect(JSON.stringify(result)).toContain('sentinel-swarm cannot check this call')
    expect(JSON.stringify(result)).toContain('/sentinel-swarm:setup')
    expect(w.writes).toEqual([])
    expect(w.shims.filter(argv => argv[3] === 'pre_write').map(argv => argv[0])).toEqual(['python3', 'python'])
  })

  test('a missing python does not hide why python3 failed', async ($, on) => {
    world(on, { serverDown: true, missing: 'python', shim: { exitCode: 1, stdout: '', stderr: 'the plugin install is missing\n' } })
    await start($)
    const result = JSON.stringify(await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' }))
    expect(result).toContain('python3 .sentinel-swarm/hook.py exited with status 1: the plugin install is missing')
    expect(result).not.toContain('no implementation for process.run')
  })

  test('the Windows Store python3 stub does not hide why python failed', async ($, on) => {
    world(on, { serverDown: true, stub: 'python3', shim: { exitCode: 1, stdout: '', stderr: 'the plugin install is missing\n' } })
    await start($)
    const result = JSON.stringify(await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' }))
    expect(result).toContain('python .sentinel-swarm/hook.py exited with status 1: the plugin install is missing')
    expect(result).not.toContain('Python was not found')
  })
})

describe("a subagent's call and a gate's deny", () => {
  const CALLS = [
    { event: 'pre_agent', call: { tool: 'Agent', subagent_type: 'general-purpose', prompt: 'x' } },
    { event: 'pre_write', call: { tool: 'Write', file_path: 'a.txt', content: 'x' } },
    { event: 'pre_shell', call: { tool: 'Bash', command: 'ls' } },
    { event: 'pre_shell', call: { tool: 'PowerShell', command: 'ls' } },
    { event: 'pre_monitor', call: { tool: 'Monitor', command: 'sleep 1' } },
    { event: 'pre_send_message', call: { tool: 'SendMessage', to: 'someone', message: 'hi' } },
    { event: 'pre_skill', call: { tool: 'Skill', skill: 'map-explore' } },
    { event: 'pre_ledger', call: { tool: 'mcp__swarm-ledger__run_status' } },
  ]

  for (const { event, call } of CALLS) {
    test(`a deny from the server stops ${call.tool} as { deny }`, async ($, on) => {
      const w = world(on, { answers: { [event]: DENY(`no ${event}`) } })
      await start($, 'swarm-driver', 'sess-driver')
      const result = await $.tool.call(call as never)
      expect(result).toEqual({ deny: `no ${event}` })
      expect(w.events().filter(name => name !== 'session_start')).toEqual([event])
    })

    test(`a subagent's ${call.tool} call posts the loop's id and the parent session, without agent_type`, async ($, on) => {
      const w = world(on, { answers: { [event]: DENY('no') } })
      await start($, 'swarm-driver', 'sess-driver')
      await $.tool.call({ ...call, agentId: 'sub-loop-1' } as never)
      const body = w.posts.find(p => p.event === event)?.body
      expect(body).toMatchObject({ agent_id: 'sub-loop-1', session_id: 'sess-driver', hook_event_name: 'PreToolUse' })
      expect(body).not.toHaveProperty('agent_type')
    })
  }

  test("the main thread's call carries no agent_id and keeps its agent_type", async ($, on) => {
    const w = world(on, { answers: { pre_write: DENY('no') } })
    await start($, 'swarm-driver', 'sess-driver')
    await $.tool.call({ tool: 'Write', file_path: 'a.txt', content: 'x' } as never)
    const body = w.posts.find(p => p.event === 'pre_write')?.body
    expect(body).toMatchObject({ session_id: 'sess-driver', agent_type: 'swarm-driver' })
    expect(body).not.toHaveProperty('agent_id')
  })
})

describe('a permission prompt held for the run panel', () => {
  const ASK = { decision: 'ask', reason: 'Write outside the allowed working directories' } as const
  const OPENED = { request_id: 4, hold_seconds: 300, wait_seconds: 25, expires_at: '2026-10-30T12:05:00.000Z' }
  const OUTSIDE = { file_path: 'C:/elsewhere/x.py', content: 'x' }

  function beneath(on: On, verdict: Record<string, unknown> = ASK) {
    on('tool.check', () => verdict as never)
  }

  async function check($: Engine, tool = 'Write', approver: string | null = 'person', call: string | null = 'toolu_1') {
    return $.tool.check({
      tool,
      input: OUTSIDE,
      ...(approver === null ? {} : { approver }),
      ...(call === null ? {} : { tool_use_id: call }),
    } as never)
  }

  test('an allow from the panel lets the call run', async ($, on) => {
    const w = world(on, { answers: { permission_request: OPENED, permission_wait: { state: 'allowed', note: null } } })
    beneath(on)
    await start($)
    expect(await check($)).toMatchObject({ decision: 'allow', reason: ALLOWED_REASON })
    expect(w.posts.find(p => p.event === 'permission_request')?.body).toMatchObject({
      session_id: 'sess-lead',
      tool_name: 'Write',
      tool_input: OUTSIDE,
      reason: ASK.reason,
    })
    expect(w.posts.find(p => p.event === 'permission_wait')?.body.request_id).toBe(4)
    expect(w.events()).not.toContain('permission_close')
  })

  test('a deny from the panel refuses the call with its note', async ($, on) => {
    world(on, { answers: { permission_request: OPENED, permission_wait: { state: 'denied', note: 'write it under src' } } })
    beneath(on)
    await start($)
    expect(await check($)).toMatchObject({ decision: 'deny', reason: `${DENIED_REASON}: write it under src` })
  })

  test('at the deadline the request expires and Claude Code asks as it would have', async ($, on) => {
    const w = world(on, { answers: { permission_request: OPENED, permission_wait: { state: 'open', note: null } } })
    beneath(on)
    await start($)
    expect(await check($)).toMatchObject(ASK)
    expect(w.events().filter(event => event === 'permission_wait').length).toBe(13)
    expect(w.posts.find(p => p.event === 'permission_close')?.body).toMatchObject({ request_id: 4, state: 'expired' })
  })

  test('a request the ledger closed falls back to the ask', async ($, on) => {
    const w = world(on, { answers: { permission_request: OPENED, permission_wait: { state: 'expired', note: null } } })
    beneath(on)
    await start($)
    expect(await check($)).toMatchObject(ASK)
    expect(w.events().filter(event => event === 'permission_wait').length).toBe(1)
  })

  test('with the ledger unreachable, or no hold, Claude Code asks', async ($, on) => {
    const w = world(on, { serverDown: true })
    beneath(on)
    await start($)
    expect(await check($)).toMatchObject(ASK)
    expect(w.shims.some(argv => argv.includes('permission_request'))).toBe(false)
  })

  test('a ledger that records no request leaves the ask alone', async ($, on) => {
    const w = world(on)
    beneath(on)
    await start($)
    expect(await check($)).toMatchObject(ASK)
    expect(w.events()).toEqual(['session_start', 'permission_request'])
  })

  test("a plugin's ask, a host approver, a query, a question, an allow and a deny are not held", async ($, on) => {
    const verdict: { current: Record<string, unknown> } = { current: { ...ASK, plugin: 'other-plugin' } }
    const w = world(on, { answers: { permission_request: OPENED, permission_wait: { state: 'allowed', note: null } } })
    on('tool.check', () => verdict.current as never)
    await start($)
    expect(await check($)).toMatchObject({ decision: 'ask', plugin: 'other-plugin' })
    verdict.current = ASK
    expect(await check($, 'Write', 'host')).toMatchObject(ASK)
    expect(await check($, 'Write', null)).toMatchObject(ASK)
    expect(await check($, 'Write', 'person', null)).toMatchObject(ASK)
    expect(await check($, 'AskUserQuestion')).toMatchObject(ASK)
    expect(await check($, 'ExitPlanMode')).toMatchObject(ASK)
    verdict.current = { decision: 'deny', reason: 'denied by a rule' }
    expect(await check($)).toMatchObject({ decision: 'deny', reason: 'denied by a rule' })
    verdict.current = { decision: 'allow' }
    expect(await check($)).toMatchObject({ decision: 'allow' })
    expect(w.events()).toEqual(['session_start'])
  })

  test('a session that is not a swarm role is not held', async ($, on) => {
    const w = world(on, { answers: { permission_request: OPENED, permission_wait: { state: 'allowed', note: null } } })
    beneath(on)
    await start($, 'general-purpose', 'sess-user')
    expect(await check($)).toMatchObject(ASK)
    expect(w.posts).toEqual([])
  })

  test('an interrupt withdraws the request and hands back the ask', async () => {
    const closed: [number, string][] = []
    const controller = new AbortController()
    const held = holdForPanel(
      {
        open: async () => OPENED,
        wait: () => new Promise(() => undefined),
        close: async (id, state) => {
          closed.push([id, state])
          return null
        },
      },
      ASK,
      controller.signal,
    )
    controller.abort()
    expect(await held).toEqual(ASK)
    expect(closed).toEqual([[4, 'withdrawn']])
  })

  test('a failing poll expires the request and never allows', async () => {
    const closed: string[] = []
    const verdict = await holdForPanel(
      {
        open: async () => OPENED,
        wait: async () => {
          throw new Error('the ledger server answered 500')
        },
        close: async (_id, state) => {
          closed.push(state)
          return null
        },
      },
      ASK,
      new AbortController().signal,
    )
    expect(verdict).toEqual(ASK)
    expect(closed).toEqual(['expired'])
  })
})

describe('classic events', () => {
  test('session_start context reaches the model', async ($, on) => {
    world(on, { answers: { session_start: { hookSpecificOutput: { hookEventName: 'SessionStart', additionalContext: 'You are lead.' } } } })
    const result = await start($)
    expect(result.additionalContext).toEqual(['You are lead.'])
  })

  test('a stop block passes through', async ($, on) => {
    world(on, { answers: { stop: { decision: 'block', reason: 'Call message_inbox.' } } })
    await start($)
    const result = await $.classic.Stop({ stop_hook_active: false } as never)
    expect(result.block).toBe('Call message_inbox.')
  })

  test('post_activity carries the time it fired; post_any does not', async ($, on) => {
    const w = world(on)
    await start($)
    await $.classic.PostToolUse({ tool_name: 'Read', tool_input: {}, tool_response: {}, tool_use_id: 'u1' } as never)
    await $.classic.PostToolUse({ tool_name: 'Write', tool_input: {}, tool_response: {}, tool_use_id: 'u2' } as never)
    const activity = w.posts.find(p => p.event === 'post_activity')
    const any = w.posts.find(p => p.event === 'post_any')
    expect(typeof activity?.body.sentinel_swarm_fired_at).toBe('string')
    expect(any?.body.sentinel_swarm_fired_at).toBeUndefined()
  })
})

const OWED = {
  wakeups: [
    { session_id: 'sess-coder', session_name: 'host-r1-coder', name: 'coder', role: 'coder', text: 'Handoff 1 returned.', wakeup_ids: [3] },
    { session_id: 'sess-oracle', session_name: 'host-oracle-1008', name: 'oracle', role: 'oracle', text: 'Phase 1 handed up. elapsed 60s', wakeup_ids: [4, 5] },
  ],
}

describe('owed wake-ups', () => {
  test('the mod pays every owed wake-up by session id after a ledger call and reports the delivered ids', async ($, on) => {
    const w = world(on, { answers: { owed: OWED } })
    await start($)
    await $.classic.PostToolUse({ tool_name: 'mcp__swarm-ledger__return_work', tool_input: {}, tool_response: {}, tool_use_id: 'u1' } as never)
    await w.clock.settle()
    expect(w.sends.map(s => s.text).sort()).toEqual(['Handoff 1 returned.', 'Phase 1 handed up. elapsed 60s'])
    expect(w.sends.find(s => s.text.startsWith('Handoff'))?.to).toContain('sess-coder')
    expect(w.sends.find(s => s.text.startsWith('Phase'))?.to).toContain('sess-oracle')
    const paid = w.posts.find(p => p.event === 'wake_sent')
    expect((paid?.body.wakeup_ids as number[]).sort()).toEqual([3, 4, 5])
  })

  test("the mod's own send passes its SendMessage gate, and a model's send to another name does not", async ($, on) => {
    const w = world(on, { answers: { owed: { wakeups: [OWED.wakeups[0]] }, pre_send_message: DENY('not in this run') }, sendAsTool: true })
    await start($)
    await $.classic.Stop({ stop_hook_active: false } as never)
    expect(w.events()).not.toContain('pre_send_message')
    expect(w.posts.find(p => p.event === 'wake_sent')?.body.wakeup_ids).toEqual([3])
    const model = await $.tool.call({ tool: 'SendMessage', to: 'nobody-here', message: 'hi' } as never)
    expect(JSON.stringify(model)).toContain('not in this run')
  })

  test('a send refused for another reason stays owed and is not retried', async ($, on) => {
    const w = world(on, { answers: { owed: { wakeups: [OWED.wakeups[0]] } }, send: () => ({ isDelivered: false, reason: 'gone' }) })
    await start($)
    await $.classic.Stop({ stop_hook_active: false } as never)
    expect(w.sends.length).toBe(1)
    expect(w.events()).not.toContain('wake_sent')
    expect(w.events().indexOf('owed')).toBeLessThan(w.events().indexOf('stop'))
  })

  test('a target that is not registered yet gets the send again after a pause', async ($, on) => {
    let tries = 0
    const w = world(on, {
      answers: { owed: { wakeups: [OWED.wakeups[0]] } },
      send: () => (++tries < 3 ? { isDelivered: false, reason: 'no live session on this machine has id sess-coder' } : { isDelivered: true }),
    })
    await start($)
    const stopped = $.classic.Stop({ stop_hook_active: false } as never)
    await w.clock.advance(2_000)
    await w.clock.advance(4_000)
    await stopped
    expect(w.sends.length).toBe(3)
    expect(w.posts.find(p => p.event === 'wake_sent')?.body.wakeup_ids).toEqual([3])
  })

  test('a send refused on an unreadable ~/.claude.json is tried again after a pause', async ($, on) => {
    let tries = 0
    const w = world(on, {
      answers: { owed: { wakeups: [OWED.wakeups[0]] } },
      send: () => (++tries < 2 ? { isDelivered: false, reason: 'JSON Parse error: Unexpected EOF' } : { isDelivered: true }),
    })
    await start($)
    const stopped = $.classic.Stop({ stop_hook_active: false } as never)
    await w.clock.advance(2_000)
    await stopped
    expect(w.sends.length).toBe(2)
    expect(w.posts.find(p => p.event === 'wake_sent')?.body.wakeup_ids).toEqual([3])
  })

  test('the Stop hook pays before it posts stop', async ($, on) => {
    const w = world(on, { answers: { owed: { wakeups: [OWED.wakeups[0]] } } })
    await start($)
    await $.classic.Stop({ stop_hook_active: false } as never)
    const order = w.events()
    expect(order.indexOf('wake_sent')).toBeLessThan(order.indexOf('stop'))
  })

  test('the Stop hook waits for a send still retrying from a ledger call', async ($, on) => {
    let tries = 0
    const w = world(on, {
      answers: { owed: { wakeups: [OWED.wakeups[0]] } },
      send: () => (++tries < 2 ? { isDelivered: false, reason: 'no live session on this machine has id sess-coder' } : { isDelivered: true }),
    })
    await start($)
    await $.classic.PostToolUse({ tool_name: 'mcp__swarm-ledger__message_post', tool_input: {}, tool_response: {}, tool_use_id: 'u1' } as never)
    const stopped = $.classic.Stop({ stop_hook_active: false } as never)
    await w.clock.advance(2_000)
    await stopped
    const order = w.events()
    expect(order.indexOf('wake_sent')).toBeLessThan(order.indexOf('stop'))
    expect(w.posts.find(p => p.event === 'stop')?.body).not.toHaveProperty('sentinel_swarm_sending')
  })

  test('a send that lands after the wait is marked sent then, and is not sent twice', async ($, on) => {
    let land: (sent: SessionSendResult) => void = () => undefined
    const w = world(on, {
      answers: { owed: { wakeups: [OWED.wakeups[0]] } },
      send: () => new Promise<SessionSendResult>(resolve => (land = resolve)),
    })
    await start($)
    const stopped = $.classic.Stop({ stop_hook_active: false } as never)
    await w.clock.advance(15_000)
    await stopped
    expect(w.events()).not.toContain('wake_sent')
    await $.classic.Stop({ stop_hook_active: false } as never)
    expect(w.sends.length).toBe(1)
    land({ isDelivered: true })
    await w.clock.settle()
    expect(w.posts.find(p => p.event === 'wake_sent')?.body.wakeup_ids).toEqual([3])
  })

  test('a target that never registers stays owed after the last retry', async ($, on) => {
    const w = world(on, {
      answers: { owed: { wakeups: [OWED.wakeups[0]] } },
      send: () => ({ isDelivered: false, reason: 'no live session on this machine has id sess-coder' }),
    })
    await start($)
    const stopped = $.classic.Stop({ stop_hook_active: false } as never)
    await w.clock.advance(2_000)
    await w.clock.advance(4_000)
    await w.clock.advance(8_000)
    await stopped
    expect(w.sends.length).toBe(4)
    expect(w.events()).not.toContain('wake_sent')
  })
})

describe('a test run that ends while the session waits', () => {
  test('the recorded result starts a turn, and polling stops once nothing runs', async ($, on) => {
    const w = world(on, { answers: { self_owed: { text: 'Test run 3 (full tests) is recorded, passed.', running: 0 } } })
    const prompts: string[] = []
    on('prompt.submit', (_$, e) => {
      prompts.push(e.text)
      return { text: e.text }
    })
    await start($)
    await w.clock.advance(15_000)
    expect(prompts).toEqual(['Test run 3 (full tests) is recorded, passed.'])
    await w.clock.advance(15_000)
    expect(w.events().filter(event => event === 'self_owed').length).toBe(1)
  })

  test('the turn it starts carries the unread messages and acknowledges them', async ($, on) => {
    const taken = { claim: 'c9', messages: [{ message_id: 4, from_name: 'coder', body: 'File one is done.' }], remaining: 0 }
    const w = world(on, { answers: { self_owed: { text: 'Message 4 is waiting.', running: 0 }, inbox_take: taken } })
    const prompts: string[] = []
    on('prompt.submit', (_$, e) => {
      prompts.push(e.text)
      return { text: e.text }
    })
    await start($)
    await w.clock.advance(15_000)
    expect(prompts.length).toBe(1)
    expect(prompts[0]).toContain('File one is done.')
    expect(prompts[0]).toContain('do not call message_inbox')
    expect(w.posts.find(p => p.event === 'inbox_ack')?.body.claim).toBe('c9')
  })

  test('a run still in flight keeps the poll going, and a ledger call restarts it', async ($, on) => {
    const answers: Record<string, unknown> = { self_owed: { text: null, running: 1 } }
    const w = world(on, { answers })
    const prompts: string[] = []
    on('prompt.submit', (_$, e) => {
      prompts.push(e.text)
      return { text: e.text }
    })
    await start($)
    await w.clock.advance(15_000)
    answers.self_owed = { text: null, running: 0 }
    await w.clock.advance(15_000)
    await w.clock.advance(15_000)
    expect(w.events().filter(event => event === 'self_owed').length).toBe(2)
    await $.classic.PostToolUse({ tool_name: 'mcp__swarm-ledger__tests_run', tool_input: {}, tool_response: {}, tool_use_id: 'u1' } as never)
    await w.clock.advance(15_000)
    expect(w.events().filter(event => event === 'self_owed').length).toBe(3)
    expect(prompts).toEqual([])
  })

  test('an idle session the ledger asks to poll keeps polling with no test run, and delivers a wake-up that arrives later', async ($, on) => {
    const answers: Record<string, unknown> = { self_owed: { text: null, running: 0, poll: true } }
    const w = world(on, { answers })
    const prompts: string[] = []
    on('prompt.submit', (_$, e) => {
      prompts.push(e.text)
      return { text: e.text }
    })
    await start($)
    await w.clock.advance(15_000)
    await w.clock.advance(15_000)
    expect(w.events().filter(event => event === 'self_owed').length).toBe(2)
    answers.self_owed = { text: 'The run resumed. Read directive_inbox.', running: 0, poll: true }
    await w.clock.advance(15_000)
    expect(prompts).toEqual(['The run resumed. Read directive_inbox.'])
    answers.self_owed = { text: null, running: 0, poll: false }
    await w.clock.advance(15_000)
    await w.clock.advance(15_000)
    expect(w.events().filter(event => event === 'self_owed').length).toBe(4)
  })
})

describe("a model's SendMessage", () => {
  test('a swarm session name goes to the live session by its id', async ($, on) => {
    const w = world(on, { answers: { send_target: { session_id: 'sess-mgr', name: 'mgr-p1-phase-1' } } })
    await start($)
    const result = await $.session.send({ to: 'host-r1-mgr-p1-phase-1 [a1b2c3]', text: 'Handoff 1 is waiting.', origin: { kind: 'model' } } as never)
    expect(result.isDelivered).toBe(true)
    expect(w.posts.find(p => p.event === 'send_target')?.body.to).toBe('host-r1-mgr-p1-phase-1 [a1b2c3]')
    expect(w.sends.length).toBe(1)
    expect(w.sends[0]?.to).toContain('sess-mgr')
    expect(w.sends[0]?.to).not.toContain('host-r1')
  })

  test('a name the ledger does not resolve is sent as the model wrote it', async ($, on) => {
    const w = world(on)
    await start($)
    await $.session.send({ to: 'someone-else', text: 'hi', origin: { kind: 'model' } } as never)
    expect(w.sends.map(s => s.to)).toEqual(['someone-else'])
  })

  test('a send outside a swarm session asks the ledger nothing', async ($, on) => {
    const w = world(on)
    await start($, 'general-purpose', 'sess-user')
    await $.session.send({ to: 'host-r1-mgr-p1-phase-1', text: 'hi', origin: { kind: 'model' } } as never)
    expect(w.events()).not.toContain('send_target')
  })
})

describe('the inbox inside a wake-up', () => {
  const TAKEN = { claim: 'c1', messages: [{ message_id: 7, from_name: 'manager', body: 'Start module 2.' }], remaining: 0 }

  test('a delivery carries the unread messages and acknowledges the claim', async ($, on) => {
    const w = world(on, { answers: { inbox_take: TAKEN } })
    await start($)
    const result = await $.session.receive({ origin: { kind: 'peer', plugin: 'sentinel-swarm' }, text: 'Message 7 from manager is waiting.' } as never)
    expect(result.text).toContain('Start module 2.')
    expect(result.text).toContain('do not call message_inbox')
    expect(w.posts.find(p => p.event === 'inbox_ack')?.body.claim).toBe('c1')
  })

  test('a consumed delivery releases the claim', async ($, on) => {
    const w = world(on, { answers: { inbox_take: TAKEN }, consume: true })
    await start($)
    await $.session.receive({ origin: { kind: 'peer' }, text: 'ping' } as never)
    expect(w.events()).toContain('inbox_release')
    expect(w.events()).not.toContain('inbox_ack')
  })
})

describe('the swarm status tool', () => {
  type Status = { running: boolean; repo: string; tasks: { open: number; done: number } | null; agents: unknown[] }

  function server(on: On, health: { status: number; body: unknown } | null, snapshot: PanelSnapshot | null = null) {
    const urls: string[] = []
    on('fs.read', (_$, e) => {
      const path = hostPath(e.path)
      if (path === `${CWD}/.sentinel-swarm/server.json`) return { value: JSON.stringify({ port: 47999 }) }
      if (path === `${CWD}/.sentinel-swarm/http-token`) return { value: `${TOKEN}\n` }
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('http.fetch', (_$, e) => {
      urls.push(e.url)
      if (health === null) throw new Error('connection refused')
      if (e.url.endsWith('/health')) return { value: { status: health.status, ok: health.status === 200, headers: {}, text: JSON.stringify(health.body) } }
      if (snapshot === null) return { value: { status: 404, ok: false, headers: {}, text: 'Not Found' } }
      return { value: { status: 200, ok: true, headers: { 'x-sentinel-swarm-repo': encodeURIComponent(CWD) }, text: JSON.stringify(snapshot) } }
    })
    on('process.run', () => {
      throw new Error('no launcher')
    })
    return urls
  }

  async function status($: Engine, repo: string) {
    const ran = (await $.tool.call({ tool: 'mcp__sentinel-swarm__swarm_status', repo } as never)) as { result?: unknown }
    return JSON.parse(String(ran.result)) as Status
  }

  const OURS = { status: 200, body: { name: 'swarm-ledger', repo_root: '\\host\\', pid: 1 } }

  function twoCoders(): PanelSnapshot {
    const shared = task({ id: 'file_id:1', status: 'active' })
    const finished = task({ id: 'file_id:2', name: 'b.py', status: 'done' })
    const view = runView()
    const oracle = view.agents[0] as PanelAgent
    const first = agent({ agent_id: 'sess-a', name: 'coder-a', task: shared, tasks: [finished] })
    const second = agent({ agent_id: 'sess-b', name: 'coder-b', task: shared, tasks: [], ended_at: '2026-10-28T00:05:00Z' })
    const queued = agent({ agent_id: null, name: 'coder-c', queued: true, task: task({ id: 'file_id:3', status: 'waiting' }), tasks: [] })
    return { repo: CWD, generated_at: '', runs: [{ ...view, agents: [{ ...oracle, children: [first, second, queued] }] }] }
  }

  test('a ledger server that answers for the repo means a run is active, with its tasks and agents', async ($, on) => {
    const urls = server(on, OURS, twoCoders())
    expect(await status($, CWD)).toEqual({
      running: true,
      repo: CWD,
      tasks: { open: 2, done: 1 },
      agents: [
        { session_id: 'sess-oracle', name: 'oracle', role: 'oracle', run_id: 3, ended: false },
        { session_id: 'sess-a', name: 'coder-a', role: 'coder', run_id: 3, ended: false },
        { session_id: 'sess-b', name: 'coder-b', role: 'coder', run_id: 3, ended: true },
      ],
    })
    expect(urls[0]).toBe('http://127.0.0.1:47999/health')
  })

  test('a task two agents list counts once, and the whole-run task counts as none', async ($, on) => {
    server(on, OURS, twoCoders())
    const { tasks } = await status($, CWD)
    expect(tasks).toEqual({ open: 2, done: 1 })
  })

  test('a run that has ended adds no tasks or agents', async ($, on) => {
    const snapshot = twoCoders()
    const [view] = snapshot.runs as [PanelRunView]
    server(on, OURS, { ...snapshot, runs: [{ ...view, run: { ...view.run, ended_at: '2026-10-28T01:00:00Z' } }] })
    expect(await status($, CWD)).toEqual({ running: true, repo: CWD, tasks: { open: 0, done: 0 }, agents: [] })
  })

  test('a running server whose snapshot cannot be read reports unknown tasks', async ($, on) => {
    server(on, OURS)
    expect(await status($, CWD)).toEqual({ running: true, repo: CWD, tasks: null, agents: [] })
  })

  test('a server that does not answer means no run is active', async ($, on) => {
    server(on, null)
    expect(await status($, CWD)).toEqual({ running: false, repo: CWD, tasks: null, agents: [] })
  })

  test('a server for another repo means none is active here', async ($, on) => {
    server(on, { status: 200, body: { name: 'swarm-ledger', repo_root: 'C:/other', pid: 1 } }, twoCoders())
    expect(await status($, CWD)).toEqual({ running: false, repo: CWD, tasks: null, agents: [] })
  })

  test('a repo without server.json asks no server', async ($, on) => {
    const urls = server(on, { status: 200, body: { name: 'swarm-ledger', repo_root: 'C:/elsewhere', pid: 1 } })
    expect((await status($, 'C:/elsewhere')).running).toBe(false)
    expect(urls).toEqual([])
  })
})

describe('the run panel', () => {
  test('opens on a repo with no ledger and no server', async ($, on) => {
    const opened: string[] = []
    const launched: string[][] = []
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', (_$, e) => {
      opened.push(e.id)
      return { value: { isPlaced: true } }
    })
    on('fs.read', (_$, e) => {
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('process.run', (_$, e) => {
      launched.push([...e.argv])
      return {
      value: { ...RAN_OK, exitCode: 0, stdout: JSON.stringify({ repo: 'C:/fresh', generated_at: '', runs: [], error: 'no ledger' }) },
      }
    })
    const ran = (await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: 'C:/fresh' } as never)) as { result?: unknown }
    expect(String(ran.result)).toBe('Swarm panel opened on C:/fresh.')
    expect(opened).toEqual(['swarm-run'])
    await clock.settle()
    expect(launched.find(argv => argv.includes('panel'))?.slice(-3)).toEqual(['panel', '--repo', 'C:/fresh'])
  })

  const view = (ended: boolean) => ({ run: { run_id: 3, ended_at: ended ? '2026-10-27T00:00:00Z' : null } }) as PanelRunView

  test('says how to start a run when none is active', () => {
    expect(startHint([], false)[0]).toBe('No swarm has run in this repo.')
    expect(startHint([view(true)], false)).toEqual(['No run is active.', 'To start a run, run /sentinel-swarm:run with a PRD.'])
    expect(startHint([view(false)], false)[1]).toBe('To continue it, run /sentinel-swarm:resume.')
    expect(startHint([view(false)], true)).toEqual([])
  })
})

function task(overrides: Partial<PanelTask> = {}): PanelTask {
  return { id: 'file_id:1', name: 'a.py', path: null, state: 'claimed', status: 'active', owners: [], summary: null, has_brief: false, brief: null, review: null, ...overrides }
}

function agent(overrides: Partial<PanelAgent> = {}): PanelAgent {
  return {
    agent_id: 'sess-coder',
    name: 'coder-a',
    role: 'coder',
    model: 'sonnet',
    effort: null,
    state: 'working',
    queued: false,
    session_name: 'host-r3-coder-a',
    transcript_path: 'C:/t/coder.jsonl',
    session: 'busy',
    testing: false,
    background: 0,
    parked: false,
    park_reason: null,
    ended_at: null,
    end_reason: null,
    phase: null,
    module: null,
    file: null,
    activity: null,
    heartbeat_at: null,
    started_at: '2026-10-28T00:00:00Z',
    owed: 0,
    unread: 0,
    task: task(),
    tasks: [],
    request: null,
    recent: null,
    children: [],
    ...overrides,
  }
}

const WRITE_REQUEST: PanelRequest = { kind: 'tool', tool: 'Write', input: '.claude/scratch/x.py' }

function runView(overrides: Partial<PanelRunView> = {}): PanelRunView {
  const oracle = agent({
    agent_id: 'sess-oracle',
    name: 'oracle',
    role: 'oracle',
    session_name: 'host-oracle',
    transcript_path: null,
    task: task({ id: 'run:3', name: 'all phases', state: 'active' }),
  })
  return {
    run: { run_id: 3, state: 'active', outcome: null, branch: null, started_at: '2026-10-28T00:00:00Z', ended_at: null, elapsed_s: 60 },
    agents: [{ ...oracle, children: [agent({ request: WRITE_REQUEST })] }],
    counts: { live: 2 },
    waiting: { questions: [], findings: [], paused: null, permissions: [] },
    ...overrides,
  }
}

const HELD: PanelPermission = {
  request_id: 4,
  agent: 'coder-a',
  tool: 'Write',
  summary: 'C:/elsewhere/x.py',
  reason: 'Write outside the allowed working directories',
  asked_at: '2026-10-30T12:00:00.000Z',
  expires_at: '2026-10-30T12:05:00.000Z',
}

const SESSION_WAIT: PanelSessionWait = { sessionId: 'sess-coder', name: 'host-r3-coder-a', waitingFor: 'permission prompt' }

describe('which rows the panel dims', () => {
  test('ended, released, parked, gone, approved and not-started rows dim; working rows do not', () => {
    expect(dimmed(agent())).toBe(false)
    expect(dimmed(agent({ ended_at: '2026-10-28T01:00:00Z' }))).toBe(true)
    expect(dimmed(agent({ state: 'released' }))).toBe(true)
    expect(dimmed(agent({ state: 'parked' }))).toBe(true)
    expect(dimmed(agent({ parked: true, park_reason: 'waiting for memory to resume it for a wake-up' }))).toBe(true)
    expect(dimmed(agent({ session: 'gone' }))).toBe(true)
    expect(dimmed(agent({ task: task({ state: 'approved' }) }))).toBe(true)
    expect(dimmed(agent({ queued: true, state: 'queued', session: null }))).toBe(true)
    expect(dimmed(agent({ role: 'manager', task: task({ state: 'planned' }) }))).toBe(true)
    expect(dimmed(agent({ role: 'lead', task: task({ state: 'planned' }) }))).toBe(false)
  })

  test('a waiting agent shows the warning glyph and a queued one the idle glyph', () => {
    expect(mark(agent(), true)).toEqual(['⚠', 'warning'])
    expect(mark(agent({ queued: true, session: null }))).toEqual(['○', undefined])
    expect(mark(agent({ state: 'parked' }))).toEqual(['⏸', 'warning'])
  })
})

describe('the phases the Oracle has not started', () => {
  const phases = (count: number) => Array.from({ length: count }, (_, i) => task({ id: `phase_id:${i + 1}`, name: `p${i + 1}-x`, state: 'planned', status: 'waiting' }))
  const oracleWith = (count: number) => agent({ agent_id: 'sess-oracle', name: 'oracle', role: 'oracle', tasks: phases(count) })
  const closed = () => false

  test('sit under one group row that starts closed for a long list', () => {
    const rows = flatten([oracleWith(9)], false, 'run:3', (key, fallback) => fallback)
    expect(rows.map(row => row.kind)).toEqual(['agent', 'group'])
    expect(rows[1]).toMatchObject({ kind: 'group', key: 'run:3/oracle/phases', label: 'phases not started', count: 9, open: false })
  })

  test('start open for a short list, and the group key closes them', () => {
    const open = flatten([oracleWith(3)], false, 'run:3', (key, fallback) => fallback)
    expect(open.map(row => row.kind)).toEqual(['agent', 'group', 'task', 'task', 'task'])
    expect(flatten([oracleWith(3)], false, 'run:3', closed).map(row => row.kind)).toEqual(['agent', 'group'])
  })
})

describe('the agent detail card', () => {
  const NOW = Date.parse('2026-11-14T10:10:00Z')

  test('lists what the agent is, what it does, and how to open its session', () => {
    const facts = agentFacts(agent({ activity: 'tests_run', heartbeat_at: '2026-11-14T10:09:30Z', file: 'src/a.ts', unread: 2 }), NOW)
    expect(facts).toEqual([
      'coder · sonnet',
      'ledger working · session busy (host-r3-coder-a)',
      'doing: tests_run · last heartbeat 30s ago',
      'works on src/a.ts',
      '2 unread · 0 wake-up(s) owed',
    ])
  })

  test('shows the latest steps with their age', () => {
    expect(stepLines([{ at: '2026-11-14T10:05:00Z', kind: 'error', text: '1 failed' }], NOW)).toEqual(['✕ 1 failed  · 5m 0s ago'])
    expect(stepLines(null, NOW)).toEqual(['Reading its transcript...'])
    expect(stepLines([], NOW)).toEqual(['No steps recorded in its transcript yet.'])
  })
})

describe('a file task', () => {
  test('its detail starts with the full path', () => {
    const lines = taskDetail(task({ path: 'src/pkg/a.py', brief: 'Write it.' }), 40)
    expect(lines[0]?.map(span => span.text).join('')).toBe('src/pkg/a.py')
    expect(lines[0]?.some(span => span.code)).toBe(true)
    expect(lines[1]).toEqual([])
  })

  test('a task without a path starts with its brief', () => {
    const lines = taskDetail(task({ brief: 'Write it.' }), 40)
    expect(lines[0]?.map(span => span.text).join('')).toBe('Write it.')
  })
})

describe('sessions waiting on a person', () => {
  test('the agents listing keeps only waiting sessions', () => {
    const listing = [
      { sessionId: 'a', name: 'host-r3-coder-a', status: 'waiting', waitingFor: 'permission prompt' },
      { sessionId: 'b', name: 'host-oracle', kind: 'background', state: 'waiting', waitingFor: 'input needed' },
      { sessionId: 'c', name: 'busy-one', status: 'busy' },
      { name: 'no-id', status: 'waiting' },
      { sessionId: 'd', name: 'host-oracle-2', kind: 'background', status: 'idle', state: 'blocked' },
      { sessionId: 'e', name: 'idle-one', status: 'idle', state: 'working' },
    ]
    expect(parseWaiting(JSON.stringify(listing))).toEqual([
      { sessionId: 'a', name: 'host-r3-coder-a', waitingFor: 'permission prompt' },
      { sessionId: 'b', name: 'host-oracle', waitingFor: 'input needed' },
      { sessionId: 'd', name: 'host-oracle-2', waitingFor: 'blocked' },
    ])
    expect(parseWaiting('not json')).toEqual([])
  })
})

describe('what waits on you', () => {
  test('a waiting session sits under its agent and says where to answer', () => {
    const [item, ...rest] = attention(runView(), [SESSION_WAIT])
    expect(rest).toEqual([])
    expect(item).toMatchObject({ agent: 'coder-a', title: 'waits on a permission prompt', lines: ['Write: .claude/scratch/x.py'], directiveId: null })
    expect(item?.where).toContain('agent view')
    expect(item?.where).toContain('host-r3-coder-a')
  })

  test('a waiting or blocked session with no pending request is not listed', () => {
    const base = runView()
    const oracle = base.agents[0] as PanelAgent
    const view = { ...base, agents: [{ ...oracle, children: [agent({ request: null })] }] }
    expect(attention(view, [SESSION_WAIT, { ...SESSION_WAIT, waitingFor: 'blocked' }])).toEqual([])
  })

  test('a session matches by its name when its id changed', () => {
    const items = attention(runView(), [{ ...SESSION_WAIT, sessionId: 'other-id' }])
    expect(items.map(i => i.agent)).toEqual(['coder-a'])
  })

  test('a session outside the run is not listed', () => {
    expect(attention(runView(), [{ ...SESSION_WAIT, sessionId: 'x', name: 'someone-else' }])).toEqual([])
  })

  test('a question sits under the Oracle, a stall and a pause sit at the top', () => {
    const view = runView({
      run: { ...runView().run, state: 'paused' },
      waiting: {
        questions: [{ directive_id: 7, question: 'Which branch?', asked_at: 'T' }],
        findings: [
          { finding_id: 1, kind: 'run_stalled', agent: 'oracle', detail: 'No agent has worked for 30 minutes.', since: 'T' },
          { finding_id: 2, kind: 'needs_user', agent: 'coder-a', detail: 'coder-a waits on a permission prompt', since: 'T' },
        ],
        paused: 'the build needs a licence key',
        permissions: [],
      },
    })
    const items = attention(view, [])
    expect(items.map(i => [i.agent, i.title])).toEqual([
      ['oracle', 'asks you (directive 7)'],
      [null, 'the run has stalled'],
      ['coder-a', 'coder-a needs you'],
      [null, 'the run is paused'],
    ])
    expect(items[0]?.directiveId).toBe(7)
  })

  test('the session wait replaces the watchdog finding for the same agent', () => {
    const view = runView({
      waiting: { questions: [], findings: [{ finding_id: 2, kind: 'needs_user', agent: 'coder-a', detail: 'waits', since: 'T' }], paused: null, permissions: [] },
    })
    expect(attention(view, [SESSION_WAIT]).map(i => i.key)).toEqual(['wait:3:coder-a'])
  })

  test('a held permission request sits under its agent with Allow and Deny', () => {
    const view = runView({
      waiting: {
        questions: [],
        findings: [{ finding_id: 2, kind: 'needs_user', agent: 'coder-a', detail: 'waits on a held request', since: 'T' }],
        paused: null,
        permissions: [HELD],
      },
    })
    const items = attention(view, [])
    expect(items.map(i => i.key)).toEqual(['permission:3:4'])
    expect(items[0]).toMatchObject({
      agent: 'coder-a',
      title: 'asks to run Write (permission request 4)',
      lines: ['Write: C:/elsewhere/x.py', 'Write outside the allowed working directories'],
      directiveId: null,
      permissionId: 4,
    })
    expect(items[0]?.where).toMatch(/^Answer by .+, or in agent view after\.$/)
  })

  test('an ended run waits on nobody', () => {
    const view = runView({
      run: { ...runView().run, ended_at: '2026-10-28T02:00:00Z' },
      waiting: { questions: [{ directive_id: 7, question: '?', asked_at: 'T' }], findings: [], paused: null, permissions: [] },
    })
    expect(attention(view, [SESSION_WAIT])).toEqual([])
  })
})

describe('your directives', () => {
  const NOW = Date.parse('2026-11-14T10:10:00Z')
  const sent = (overrides: Partial<PanelDirective> = {}): PanelDirective => ({
    directive_id: 7,
    source: 'user_chat',
    sender: 'alex',
    body: 'Scope it to phase 1.',
    status: 'unread',
    at: '2026-11-14T10:05:00Z',
    note: null,
    outcome: null,
    ...overrides,
  })

  test('each line names the state, its age, the note, and the start of the text', () => {
    expect(directiveLine(sent(), NOW)).toBe('#7 unread, sent 5m 0s ago · Scope it to phase 1.')
    expect(directiveLine(sent({ status: 'seen', at: '2026-11-14T10:08:00Z' }), NOW)).toBe('#7 seen 2m 0s ago · Scope it to phase 1.')
    expect(directiveLine(sent({ status: 'queued', note: 'after the review' }), NOW)).toBe('#7 queued 5m 0s ago: after the review · Scope it to phase 1.')
    expect(directiveLine(sent({ status: 'resolved', outcome: 'applied', note: 'Updated phase 1.' }), NOW)).toBe('#7 applied 5m 0s ago: Updated phase 1. · Scope it to phase 1.')
    expect(directiveLine(sent({ status: 'resolved' }), NOW)).toContain('#7 answered')
    expect(directiveLine(sent({ status: 'needs_user', note: 'Which branch?' }), NOW)).toContain('waits on your answer: Which branch?')
    expect(directiveLine(sent({ body: 'x'.repeat(80) }), NOW)).toContain(`${'x'.repeat(39)}…`)
  })

  test('the panel lists them under the run', async ($, on) => {
    const at = new Date(Date.now() - 300_000).toISOString()
    const view = runView({ directives: [sent({ at }), sent({ directive_id: 8, status: 'queued', note: 'after the review', at })] })
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [view] }
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('process.run', (_$, e) => ({ value: { ...RAN_OK, exitCode: 0, stdout: e.argv[0] === 'claude' ? '[]' : JSON.stringify(snapshot) } }))
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: { title: 'Swarm', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } } as never)
    expect(await ui.find({ type: 'Text', text: /Your directives/ })).toBeDefined()
    expect((await ui.find({ key: 'directive:3:7' }))?.text).toMatch(/#7 unread, sent 5m \d+s ago/)
    expect((await ui.find({ key: 'directive:3:8' }))?.text).toMatch(/#8 queued 5m \d+s ago: after the review/)
    await ui.unmount()
  })
})

describe('directive order and detail', () => {
  const sent = (directive_id: number, body: string): PanelDirective => ({
    directive_id, source: 'user_chat', sender: 'alex', body, status: 'seen', at: '2026-11-14T10:05:00Z', note: null, outcome: null,
  })
  const long = `${'Do the parser first. '.repeat(6)}Then stop.`

  test('lists the five newest directives, one line each, and a press opens the Messages tab', async ($, on) => {
    const view = runView({ directives: [1, 2, 3, 4, 5, 6].map(id => sent(id, long)).concat(sent(7, 'Two\nlines.')) })
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [view] }
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('process.run', (_$, e) => ({ value: { ...RAN_OK, exitCode: 0, stdout: e.argv[0] === 'claude' ? '[]' : JSON.stringify(snapshot) } }))
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: { title: 'Swarm', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } } as never)
    const order = (await ui.findAll({ type: 'Button' })).map(found => found.text).filter(text => /^▸ #/.test(text))
    expect(order.map(text => text.slice(2, 4))).toEqual(['#7', '#6', '#5', '#4', '#3'])
    expect(order.some(text => text.includes('\n'))).toBe(false)
    expect(await ui.find({ type: 'Text', text: /Then stop\./ })).toBeUndefined()
    expect((await ui.find({ key: 'tasks-block:3' }))?.props.marginTop).toBe(1)
    expect((await ui.find({ key: 'tasks-block:3' }))?.props.marginBottom).toBe(1)
    await ui.press({ key: 'directive-open:3:7' })
    await clock.settle()
    expect(await ui.find({ type: 'Text', text: /Messages \(|No messages yet|Reading the messages/ })).toBeDefined()
    await ui.unmount()
  })

  test('waiting questions come newest first', () => {
    const questions = [7, 8].map(directive_id => ({ directive_id, question: 'Which?', asked_at: null }))
    const view = runView({ waiting: { questions, findings: [], paused: null, permissions: [] } })
    expect(attention(view, []).map(item => item.directiveId)).toEqual([8, 7])
  })
})

describe('the messages tab', () => {
  const entry = (id: string, body: string) => ({ id, from: 'lead-a', to: 'mgr-a', body, at: '2026-11-14T10:05:00Z', unread: id === 'm2' })
  const long = `${'The parser module is ready. '.repeat(5)}Last words.`

  test('lists every message of the run and opens one to its full text', async ($, on) => {
    const view = { ...runView(), messages: [entry('m2', long), entry('m1', 'Short.')] }
    const reads: string[][] = []
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [{ id: 'swarm-run' }] }) as never)
    on('process.run', (_$, e) => {
      reads.push([...e.argv])
      return { value: { ...RAN_OK, exitCode: 0, stdout: e.argv[0] === 'claude' ? '[]' : JSON.stringify({ repo: CWD, generated_at: '', runs: [view] }) } }
    })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: { title: 'Swarm', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } } as never)
    await ui.press({ key: 'tab-messages' })
    await clock.settle()
    expect(reads.some(argv => argv.includes('--messages'))).toBe(true)
    expect((await ui.find({ key: 'message:3:m2' }))?.text).toContain('lead-a → mgr-a')
    expect((await ui.find({ key: 'message:3:m1' }))?.text).toContain('Short.')
    expect((await ui.find({ key: 'rule:3:m1' }))?.text).toBe('─'.repeat(80))
    expect(await ui.find({ key: 'rule:3:m2' })).toBeUndefined()
    expect(await ui.find({ type: 'Text', text: /Last words\./ })).toBeUndefined()
    await ui.press({ key: 'message-open:3:m2' })
    await clock.settle()
    expect((await ui.find({ key: 'message:3:m2' }))?.text).toContain('Last words.')
    await ui.unmount()
  })
})

describe('the panel draws what waits on you', () => {
  const PANE_PROPS = { title: 'Swarm', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } as const
  const LISTING = JSON.stringify([{ sessionId: 'sess-coder', name: 'host-r3-coder-a', status: 'waiting', waitingFor: 'permission prompt' }])

  test('the top section and the red box show the request, and an answer goes back as a directive reply', async ($, on) => {
    const launched: string[][] = []
    const toasts: string[] = []
    const base = runView({ waiting: { questions: [{ directive_id: 7, question: 'Which branch?', asked_at: 'T' }], findings: [], paused: null, permissions: [] } })
    const gone = agent({ agent_id: 'sess-b', name: 'coder-b', session_name: 'host-r3-coder-b', session: 'gone', task: task({ id: 'file_id:2', name: 'b.py' }) })
    const oracle = base.agents[0] as PanelAgent
    const view = { ...base, agents: [{ ...oracle, children: [...oracle.children, gone] }] }
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [view] }
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('ui.toast', (_$, e) => {
      toasts.push(String((e as { text?: unknown }).text ?? ''))
      return { value: undefined }
    })
    on('fs.read', (_$, e) => {
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('process.run', (_$, e) => {
      launched.push([...e.argv])
      const stdout = e.argv[0] === 'claude' ? LISTING : e.argv.includes('directive') ? '{}' : JSON.stringify(snapshot)
      return { value: { ...RAN_OK, exitCode: 0, stdout } }
    })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    expect(await ui.find({ type: 'Text', text: /Waiting on you \(2\)/ })).toBeDefined()
    const box = await ui.find({ key: 'wait:3:coder-a' })
    expect(box?.props.borderColor).toBe('error')
    expect(box?.text).toContain('Write: .claude/scratch/x.py')
    expect(box?.text).toContain('host-r3-coder-a')
    expect((await ui.find({ key: 'question:3:7' }))?.text).toContain('Which branch?')
    expect((await ui.find({ type: 'Text', text: /^a\.py$/ }))?.props.wrap).toBe('truncate-start')
    const nameOf = async (name: string) => (await ui.findAll({ type: 'Text', text: new RegExp(`^${name}$`) })).find(t => t.props.color === '#ff8700')
    expect((await nameOf('coder-b'))?.props.dimColor).toBe(true)
    expect((await nameOf('coder-a'))?.props.dimColor).toBe(false)
    await ui.press({ key: 'tab-help' })
    expect(await ui.find({ type: 'Text', text: /dimmed: ended or not started/ })).toBeDefined()
    await ui.press({ key: 'tab-run' })

    await (ui as unknown as { input: (target: { key: string; text: string }) => Promise<unknown> }).input({ key: 'answer:question:3:7', text: 'use main' })
    await clock.settle()
    const reply = launched.find(argv => argv.includes('directive')) ?? []
    expect(reply.slice(reply.indexOf('directive'))).toEqual([
      'directive',
      '--repo',
      CWD,
      '--source',
      'user_chat',
      '--sender',
      'run panel',
      '--reply-to',
      '7',
      '--',
      'use main',
    ])
    expect(toasts).toEqual(['Sent your answer to directive 7.'])
    expect((await ui.find({ key: 'question:3:7' }))?.text).toContain('The Oracle reads it at its next step.')
    const asked = launched.filter(argv => argv.includes('panel')).pop() ?? []
    expect(asked).toContain('--waiting=sess-coder')
    expect(asked).toContain('--waiting=host-r3-coder-a')
    await ui.unmount()
  })

  test('a send that fails says so in the box and keeps the answer', async ($, on) => {
    const view = runView({ waiting: { questions: [{ directive_id: 7, question: 'Which branch?', asked_at: 'T' }], findings: [], paused: null, permissions: [] } })
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [view] }
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('ui.toast', () => ({ value: undefined }))
    on('process.run', (_$, e) => {
      if (e.argv.includes('directive')) return { value: { ...RAN_OK, exitCode: 1, stdout: '', stderr: 'cannot submit the directive: no active run\n' } }
      return { value: { ...RAN_OK, exitCode: 0, stdout: e.argv[0] === 'claude' ? '[]' : JSON.stringify(snapshot) } }
    })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    await (ui as unknown as { input: (target: { key: string; text: string }) => Promise<unknown> }).input({ key: 'answer:question:3:7', text: 'use main' })
    await clock.settle()
    const box = await ui.find({ key: 'question:3:7' })
    expect(box?.text).toContain('Not sent')
    expect(box?.text).toContain('no active run')
    expect((await ui.find({ key: 'answer:question:3:7' }))?.props.value).toBe('use main')
    await ui.unmount()
  })

  test('clicking an agent opens its detail card, which reads its recent steps', async ($, on) => {
    const launched: string[][] = []
    const steps = [{ at: null, kind: 'tool', text: 'Bash npx vitest run src/a.test.ts' }]
    const plain = runView()
    const oracle = plain.agents[0] as PanelAgent
    const detailed = { ...plain, agents: [{ ...oracle, children: [agent({ recent: steps as PanelAgent['recent'] })] }] }
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('process.run', (_$, e) => {
      launched.push([...e.argv])
      const view = e.argv.includes('--detail=sess-coder') ? detailed : plain
      const stdout = e.argv[0] === 'claude' ? '[]' : JSON.stringify({ repo: CWD, generated_at: '', runs: [view] })
      return { value: { ...RAN_OK, exitCode: 0, stdout } }
    })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    expect(await ui.find({ key: 'run:3/oracle/coder-a:card' })).toBeUndefined()
    await ui.press({ key: 'run:3/oracle/coder-a' })
    await clock.settle()
    const card = await ui.find({ key: 'run:3/oracle/coder-a:card' })
    expect(card?.text).toContain('ledger working · session busy (host-r3-coder-a)')
    expect(card?.text).toContain('Bash npx vitest run src/a.test.ts')
    expect(card?.text).toContain('run claude agents and open host-r3-coder-a')
    expect(launched.some(argv => argv.includes('--detail=sess-coder'))).toBe(true)

    await ui.press({ key: 'run:3/oracle/coder-a:card-close' })
    await clock.settle()
    expect(await ui.find({ key: 'run:3/oracle/coder-a:card' })).toBeUndefined()
    await ui.unmount()
  })

  test('Allow and Deny answer a held permission request through the launcher', async ($, on) => {
    const launched: string[][] = []
    const toasts: string[] = []
    const view = runView({ waiting: { questions: [], findings: [], paused: null, permissions: [HELD] } })
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [view] }
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('ui.toast', (_$, e) => {
      toasts.push(String((e as { text?: unknown }).text ?? ''))
      return { value: undefined }
    })
    on('fs.read', (_$, e) => {
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('process.run', (_$, e) => {
      launched.push([...e.argv])
      const refused = e.argv.includes('--deny')
      if (refused && e.argv[0] === 'python') throw new Error('not installed')
      if (refused && e.argv[0] === 'py') return { value: { ...RAN_OK, exitCode: 9009, stdout: '', stderr: 'Python was not found' } }
      const stdout = e.argv[0] === 'claude' ? '[]' : e.argv.includes('permission') ? '{}' : JSON.stringify(snapshot)
      return { value: { ...RAN_OK, exitCode: refused ? 1 : 0, stdout, stderr: refused ? 'cannot answer the permission request: permission request 4 is allowed, not open\n' : '' } }
    })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    const box = await ui.find({ key: 'permission:3:4' })
    expect(box?.props.borderColor).toBe('error')
    expect(box?.text).toContain('Write: C:/elsewhere/x.py')
    expect((await ui.find({ key: 'decide:permission:3:4' }))?.text).toContain('Answer by ')
    expect(box?.text.split('Answer by ')).toHaveLength(2)
    await ui.press({ key: 'allow:permission:3:4' })
    await clock.settle()
    const allowed = launched.find(argv => argv.includes('permission')) ?? []
    expect(allowed.slice(allowed.indexOf('permission'))).toEqual(['permission', '--repo', CWD, '--id', '4', '--allow'])
    expect(toasts).toEqual(['Allowed permission request 4.'])

    await ui.press({ key: 'deny:permission:3:4' })
    await clock.settle()
    expect(launched.some(argv => argv.includes('--deny'))).toBe(true)
    expect(toasts[1]).toContain('Permission request 4 was not answered')
    expect(toasts[1]).toContain('not open')
    await ui.unmount()
  })

  const TOKEN_FILE = `${CWD}/.sentinel-swarm/http-token`
  const SERVER_FILE = `${CWD}/.sentinel-swarm/server.json`
  const ROUTE = 'http://127.0.0.1:47999/panel'
  const served = (text: string, headers: Record<string, string> = { 'x-sentinel-swarm-repo': encodeURIComponent(CWD) }) => ({
    value: { status: 200, ok: true, headers, text },
  })

  type Launch = (argv: readonly string[]) => { exitCode: number; stdout: string; stderr?: string }

  function withServer(
    on: On,
    answer: (url: string) => ReturnType<typeof served> | { value: { status: number; ok: boolean; headers: Record<string, string>; text: string } },
    launch: Launch = () => ({ exitCode: 1, stdout: '' }),
  ) {
    const urls: string[] = []
    const headers: Record<string, string>[] = []
    const launched: string[][] = []
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('ui.toast', () => ({ value: undefined }))
    on('fs.read', (_$, e) => {
      const path = hostPath(e.path)
      if (path === SERVER_FILE) return { value: JSON.stringify({ port: 47999 }) }
      if (path === TOKEN_FILE) return { value: `${TOKEN}\n` }
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('http.fetch', (_$, e) => {
      urls.push(e.url)
      headers.push((e.init?.headers ?? {}) as Record<string, string>)
      if (e.url.endsWith('/health')) return served(JSON.stringify({ name: 'swarm-ledger', repo_root: CWD }), {})
      return answer(e.url)
    })
    on('process.run', (_$, e) => {
      launched.push([...e.argv])
      return { value: { ...RAN_OK, ...launch(e.argv) } }
    })
    return { clock, urls, headers, launched }
  }

  test('reads the snapshot over the ledger server route and keeps the launcher as the fallback', async ($, on) => {
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [runView()] }
    let routeAnswers = true
    const { clock, urls, headers, launched } = withServer(
      on,
      () => (routeAnswers ? served(JSON.stringify(snapshot)) : { value: { status: 404, ok: false, headers: {}, text: 'Not Found' } }),
      argv => ({ exitCode: 0, stdout: argv[0] === 'claude' ? '[]' : JSON.stringify(snapshot) }),
    )
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()

    expect(urls).toContain(ROUTE)
    expect(headers[urls.indexOf(ROUTE)]).toMatchObject({ Authorization: `Bearer ${TOKEN}`, 'X-Sentinel-Swarm-Repo': encodeURIComponent(CWD) })
    expect(launched.some(argv => argv.includes('panel'))).toBe(false)

    routeAnswers = false
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    await ui.press({ key: 'refresh' })
    await clock.settle()
    expect(launched.some(argv => argv.includes('panel'))).toBe(true)
    expect(await ui.find({ type: 'Text', text: /Run 3/ })).toBeDefined()
    await ui.unmount()
  })

  test('a task brief is fetched when its row opens, and only then', async ($, on) => {
    const plain = runView()
    const oracle = plain.agents[0] as PanelAgent
    const withBrief = (brief: string | null) => ({
      ...plain,
      agents: [{ ...oracle, children: [agent({ task: task({ has_brief: true, brief }) })] }],
    })
    const { clock, urls } = withServer(on, url =>
      served(JSON.stringify({ repo: CWD, generated_at: '', runs: [withBrief(url.includes('brief=file_id%3A1') ? 'Write the parser.' : null)] })),
    )
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    expect(urls.filter(url => url.startsWith(ROUTE)).every(url => !url.includes('brief='))).toBe(true)

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    expect(await ui.find({ key: 'run:3/oracle/coder-a#task:0' })).toBeUndefined()
    await ui.press({ key: 'run:3/oracle/coder-a#task' })
    await clock.settle()
    expect(urls.some(url => url.startsWith(ROUTE) && url.includes('brief=file_id%3A1'))).toBe(true)
    expect((await ui.find({ key: 'run:3/oracle/coder-a#task:0' }))?.text.replace(/\s+/g, ' ')).toContain('Write the parser.')

    await ui.press({ key: 'run:3/oracle/coder-a#task' })
    await clock.settle()
    const before = urls.length
    await ui.press({ key: 'refresh' })
    await clock.settle()
    expect(urls.slice(before).filter(url => url.startsWith(ROUTE)).every(url => !url.includes('brief='))).toBe(true)
    expect(await ui.find({ key: 'run:3/oracle/coder-a#task:0' })).toBeUndefined()
    await ui.unmount()
  })

  test('task lists are asked for only while a Tasks group is open in the Run tab', async ($, on) => {
    const view = (todos: PanelAgent['todos']): PanelRunView => {
      const oracle = runView().agents[0] as PanelAgent
      return runView({ agents: [{ ...oracle, todos, children: [agent({ todos })] }] })
    }
    const { clock, urls } = withServer(on, url =>
      served(
        JSON.stringify({
          repo: CWD,
          generated_at: '',
          runs: [view(url.includes('todos=1') ? [{ id: '1', subject: 'Write the file', status: 'in_progress' }] : null)],
        }),
      ),
    )
    const reads = (since: number) => urls.slice(since).filter(url => url.startsWith(ROUTE))
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    expect(reads(0).length).toBeGreaterThan(0)
    expect(reads(0).some(url => url.includes('todos'))).toBe(false)

    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    expect(await ui.find({ key: 'tab-tasks' })).toBeUndefined()
    expect(await ui.find({ type: 'Text', text: /Write the file/ })).toBeUndefined()
    let before = urls.length
    await ui.press({ key: 'tasks:3' })
    await clock.settle()
    expect(reads(before).some(url => url.includes('todos=1'))).toBe(true)
    expect((await ui.findAll({ type: 'Text', text: /Write the file/ })).length).toBeGreaterThan(0)

    await ui.press({ key: 'tasks:3' })
    before = urls.length
    await ui.press({ key: 'refresh' })
    await clock.settle()
    expect(reads(before).length).toBeGreaterThan(0)
    expect(reads(before).some(url => url.includes('todos'))).toBe(false)
    expect(await ui.find({ type: 'Text', text: /Write the file/ })).toBeUndefined()
    await ui.unmount()
  })

  test('the Tasks group says it is reading until the lists arrive, and shows why a read failed', async ($, on) => {
    const unread = { ...runView(), agents: [agent({ todos: null })] }
    let fails = false
    const { clock } = withServer(
      on,
      () => {
        if (fails) return { value: { status: 404, ok: false, headers: {}, text: 'Not Found' } }
        return served(JSON.stringify({ repo: CWD, generated_at: '', runs: [unread] }))
      },
      () => ({ exitCode: 1, stdout: '', stderr: 'no ledger reader\n' }),
    )
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    await ui.press({ key: 'tasks:3' })
    await clock.settle()
    expect(await ui.find({ type: 'Text', text: /Reading the task lists/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /No agent task lists/ })).toBeUndefined()

    fails = true
    await ui.press({ key: 'refresh' })
    await clock.settle()
    expect(await ui.find({ type: 'Text', text: /Reading the task lists/ })).toBeUndefined()
    expect(await ui.find({ type: 'Text', text: /no ledger reader/ })).toBeDefined()
    await ui.unmount()
  })

  test('the launcher is asked for task lists with a flag', () => {
    expect(panelArgs({ waiting: [], detail: '', brief: '', todos: true })).toEqual(['--todos'])
    expect(panelArgs({ waiting: [], detail: '', brief: '', todos: false })).toEqual([])
  })

  test('a task whose brief has not arrived says so, and one with no brief says none', () => {
    const said = (lines: ReturnType<typeof taskDetail>) => lines.map(line => line.map(span => span.text).join('')).join(' ').replace(/\s+/g, ' ')
    expect(said(taskDetail(task({ has_brief: true, brief: null }), 40))).toContain('Reading the brief...')
    expect(said(taskDetail(task({ has_brief: false, brief: null }), 40))).toContain('No brief recorded.')
  })

  const QUESTION = { questions: [{ directive_id: 7, question: 'Which branch?', asked_at: '2026-10-30T12:00:00.000Z' }], findings: [], paused: null, permissions: [] }

  async function askedPanel($: Engine, on: On) {
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [runView({ waiting: QUESTION })] }
    const toasts: string[] = []
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [{ id: 'swarm-run' }] }) as never)
    on('ui.toast', (_$, e) => {
      toasts.push(String((e as { text?: unknown }).text ?? ''))
      return { value: undefined }
    })
    on('process.run', (_$, e) => ({ value: { ...RAN_OK, exitCode: 0, stdout: e.argv[0] === 'claude' ? '[]' : JSON.stringify(snapshot) } }))
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    return { ui, clock, toasts }
  }

  test('the answer field takes the focus first, and a press on the question asks for it', async ($, on) => {
    const { ui, clock, toasts } = await askedPanel($, on)
    expect((await ui.find({ key: 'answer:question:3:7' }))?.props.autoFocus).toBe(true)
    expect((await ui.find({ key: 'ask:question:3:7:0' }))?.text).toContain('Which branch?')
    await ui.press({ key: 'ask:question:3:7:0' })
    await clock.settle()
    expect(toasts).toHaveLength(1)
    expect(toasts[0]).toContain('The answer field did not take focus: ')
    await ui.unmount()
  })

  test('a focus the pane cannot take is shown in the panel, not dropped', async ($, on) => {
    const { ui, clock } = await askedPanel($, on)
    await ui.press({ key: 'ask:question:3:7:0' })
    await clock.settle()
    expect((await ui.find({ type: 'Text', text: /did not take focus/ }))?.props.color).toBe('error')
    await ui.unmount()
  })

  const chatBox = (on: On, draft = '') => {
    const filled: string[] = []
    const sent: { text: string; context?: readonly string[] }[] = []
    on('prompt.read', () => ({ value: { text: draft, cursor: draft.length } }) as never)
    on('prompt.fill', (_$, e) => {
      filled.push(`${(e as { mode?: string }).mode ?? 'replace'}:${e.text}`)
      return { isFilled: true, text: e.text, cursor: e.text.length } as never
    })
    on('prompt.submit', (_$, e) => {
      sent.push({ text: e.text, context: e.context })
      return { text: e.text } as never
    })
    return { filled, sent }
  }

  test('a press on the card header collapses and restores the description, and fills nothing', async ($, on) => {
    const chat = chatBox(on)
    const { ui, clock } = await askedPanel($, on)
    await ui.press({ key: 'fold:question:3:7' })
    await clock.settle()
    expect(await ui.find({ key: 'ask:question:3:7:0' })).toBeUndefined()
    expect(await ui.find({ key: 'read:question:3:7' })).toBeDefined()
    expect(await ui.find({ key: 'answer:question:3:7' })).toBeDefined()
    await ui.press({ key: 'fold:question:3:7' })
    await clock.settle()
    expect(await ui.find({ key: 'ask:question:3:7:0' })).toBeDefined()
    expect(chat.filled).toEqual([])
    await ui.unmount()
  })

  test('the copy button at the right of the actions row copies the description', async ($, on) => {
    const copied: string[] = []
    on('ui.copy', (_$, e) => {
      copied.push(e.text)
      return { value: { isCopied: true } } as never
    })
    const { ui, clock, toasts } = await askedPanel($, on)
    expect((await ui.find({ key: 'prefill:question:3:7' }))?.props.justifyContent).toBe('space-between')
    await ui.press({ key: 'copy:question:3:7' })
    await clock.settle()
    expect(copied.length).toBe(1)
    expect(copied[0]).toContain('Which branch?')
    expect(copied[0]?.split('\n')[0]).toMatch(/asks you \(directive 7\)/)
    expect(toasts).toEqual(['Directive #7 is copied.'])
    await ui.unmount()
  })

  test('the card has an Agent row with Read and Fix buttons under a blank line', async ($, on) => {
    const chat = chatBox(on)
    const { ui, clock } = await askedPanel($, on)
    expect((await ui.find({ key: 'prefill:question:3:7' }))?.props.marginTop).toBe(1)
    expect((await ui.find({ key: 'prefill:question:3:7' }))?.text.replace(/\s+/g, ' ')).toContain('Agent:')
    expect((await ui.find({ key: 'read:question:3:7' }))?.text).toBe('Read →')
    expect((await ui.find({ key: 'fix:question:3:7' }))?.text).toBe('Fix →')
    await ui.press({ key: 'read:question:3:7' })
    await clock.settle()
    expect(chat.filled).toEqual(['append:Read Directive #7 '])
    await ui.unmount()
  })

  test('the answer field is one row until the text is long', async ($, on) => {
    const { ui } = await askedPanel($, on)
    expect((await ui.find({ key: 'answer:question:3:7' }))?.props.rows).toBe(1)
    await (ui as unknown as { input: (target: { key: string; text: string }) => Promise<unknown> }).input({ key: 'answer:question:3:7', text: ' '.repeat(60) })
    expect((await ui.find({ key: 'answer:question:3:7' }))?.props.rows).toBe(3)
    await ui.unmount()
  })

  test('the fix button asks to read and solve the directive', async ($, on) => {
    const chat = chatBox(on)
    const { ui, clock } = await askedPanel($, on)
    await ui.press({ key: 'fix:question:3:7' })
    await clock.settle()
    expect(chat.filled).toEqual(['append:Read Directive #7 and solve the issue there'])
    expect(chat.sent).toEqual([])
    await ui.unmount()
  })

  test('a draft already in the chat box is kept', async ($, on) => {
    const chat = chatBox(on, 'my notes')
    const { ui, clock } = await askedPanel($, on)
    await ui.press({ key: 'fix:question:3:7' })
    await clock.settle()
    expect(chat.filled).toEqual(['append:\nRead Directive #7 and solve the issue there'])
    await ui.unmount()
  })

  test('the answer field names the directive, under a blank line, with no other hint', async ($, on) => {
    const { ui } = await askedPanel($, on)
    const field = await ui.find({ key: 'answer:question:3:7' })
    expect(field?.props.label ?? '').toBe('')
    const row = await ui.find({ key: 'row:question:3:7' })
    expect(row?.props.backgroundColor).toBe('userMessageBackground')
    expect(row?.text.startsWith(': ')).toBe(true)
    expect(field?.props.placeholder).toBe('Reply to Directive 7...')
    expect((await ui.find({ key: 'field:question:3:7' }))?.props.marginTop).toBe(1)
    expect(await ui.find({ type: 'Text', text: /Type the answer/ })).toBeUndefined()
    await ui.unmount()
  })

  test('the card header shows when the request was made, on the far side in grey', async ($, on) => {
    const { ui } = await askedPanel($, on)
    const head = await ui.find({ key: 'head:question:3:7' })
    expect(head?.props.justifyContent).toBe('space-between')
    const time = new Date('2026-10-30T12:00:00.000Z').toLocaleTimeString()
    expect(head?.text).toContain(time)
    expect((await ui.find({ type: 'Text', text: new RegExp(`^${time}$`) }))?.props.dimColor).toBe(true)
    await ui.unmount()
  })

  test('a working agent swaps between a filled and an empty circle every second', async ($, on) => {
    on('session.start', (_$, e) => ({ cwd: e.cwd }))
    on('session.cwd', () => ({ value: CWD }))
    on('tool.register', () => ({ value: { name: '' } }) as never)
    on('command.register', () => ({ value: undefined }))
    const { ui, clock } = await askedPanel($, on)
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    await clock.settle()
    const dots = async () => (await ui.findAll({ type: 'Text', text: /^[●○] $/ })).map(found => found.text)
    const first = await dots()
    await clock.advance(1_000)
    const second = await dots()
    await clock.advance(1_000)
    expect(first.length).toBeGreaterThan(0)
    expect(second).not.toEqual(first)
    expect(await dots()).toEqual(first)
    await ui.unmount()
  })

  test('an empty answer says it was not sent', async ($, on) => {
    const { ui, clock } = await askedPanel($, on)
    await (ui as unknown as { input: (target: { key: string; text: string }) => Promise<unknown> }).input({ key: 'answer:question:3:7', text: '   ' })
    await clock.settle()
    expect((await ui.find({ key: 'question:3:7' }))?.text).toContain('Not sent: the answer is empty.')
    await ui.unmount()
  })

  test('a failed read shows its reason at the top of the panel', async ($, on) => {
    const clock = mock.clock(on, { now: 1_000 })
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [] }))
    on('fs.read', (_$, e) => {
      throw new Error(`ENOENT: ${e.path}`)
    })
    on('process.run', () => ({ value: { ...RAN_OK, exitCode: 1, stdout: '', stderr: 'no ledger reader\n' } }))
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    expect((await ui.find({ type: 'Text', text: /no ledger reader/ }))?.props.color).toBe('error')
    await ui.unmount()
  })
})


describe('the pause and stop commands', () => {
  const run = async ($: Engine, command: string, args = '') => {
    const result = await $.command.run({ command, args } as never)
    return JSON.stringify(result)
  }

  test('each runs its ledger command once, for a swarm session too', async ($, on) => {
    on('session.cwd', () => ({ value: `${CWD}/src` }))
    const w = world(on, { shim: { exitCode: 0, stdout: '{"stopped": ["oracle: session ab stopped"], "failed": []}' } })
    await start($, 'swarm-oracle', 'sess-oracle')
    const said = await run($, 'swarm-stop', 'mine now')
    expect(said).toContain('Swarm run stopped.')
    expect(said).toContain('oracle: session ab stopped')
    const ran = w.shims.filter(argv => argv.includes('stop'))
    expect(ran.length).toBe(1)
    expect(ran[0]?.slice(-2)).toEqual(['--reason', 'mine now'])
    expect(ran[0]?.[ran[0].indexOf('--repo') + 1]).toBe(CWD)
  })

  test('a failed stop says which sessions still run, and does not run again', async ($, on) => {
    on('session.cwd', () => ({ value: CWD }))
    const w = world(on, { shim: { exitCode: 1, stdout: '{"stopped": [], "failed": ["coder-a: session cd not stopped"]}' } })
    await start($)
    expect(await run($, 'swarm-stop')).toContain('did NOT stop')
    expect(w.shims.filter(argv => argv.includes('stop')).length).toBe(1)
  })

  test("a refused pause shows the ledger's reason", async ($, on) => {
    on('session.cwd', () => ({ value: CWD }))
    on('fs.read', () => {
      throw new Error('ENOENT')
    })
    on('process.run', () => ({ value: { exitCode: 1, stdout: '', stderr: 'cannot pause the run: no active run' } as never }))
    expect(await run($, 'swarm-pause')).toContain('no active run')
  })

  test('a command that ran and crashed is not run again', async ($, on) => {
    on('session.cwd', () => ({ value: CWD }))
    const w = world(on, { shim: { exitCode: 1, stdout: '' } })
    await start($)
    expect(await run($, 'swarm-pause')).toContain('failed')
    expect(w.shims.filter(argv => argv.includes('pause')).length).toBe(1)
  })
})

describe('the swarm row and the control tool', () => {
  const user = ($: Engine, kind: string) => $.prompt.submit({ text: 'x', origin: { kind } } as never)
  const call = async ($: Engine, action: string) =>
    JSON.stringify(await $.tool.call({ tool: 'mcp__sentinel-swarm__swarm_control', action } as never))

  const PANE_PROPS_TASKS = { title: 'Swarm', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} }
  const RAN = { shim: { exitCode: 0, stdout: '{"state": "paused"}' } }
  const BAND_PROPS = { hasSurvey: false, isCollapsed: false, isWorking: false, maxRows: 20, bodyColumns: 80, scroll: { offset: 0, bodyRows: 19 }, view: {} }
  const served = (state: string) => ({ '': { repo: CWD, generated_at: '', runs: [{ run: { run_id: 3, state, ended_at: null }, agents: [] }] } })

  function session(on: On, options: Options = RAN) {
    on('session.cwd', () => ({ value: CWD }))
    on('prompt.submit', (_$, e) => ({ text: e.text }) as never)
    return world(on, options)
  }

  test('runs the command on a turn the user started', async ($, on) => {
    const w = session(on)
    await user($, 'composer')
    expect(await call($, 'pause')).toContain('paused')
    expect(w.shims.filter(argv => argv.includes('pause')).length).toBe(1)
  })

  test('is refused on a turn an agent or a plugin started', async ($, on) => {
    const w = session(on)
    await user($, 'composer')
    await user($, 'peer')
    expect(await call($, 'resume')).toContain('Only the user')
    expect(w.shims.some(argv => argv.includes('resume'))).toBe(false)
  })

  test('is refused on the prompt that launched a swarm session', async ($, on) => {
    const w = session(on)
    await start($)
    await user($, 'composer')
    expect(await call($, 'resume')).toContain('Only the user')
    await user($, 'composer')
    expect(await call($, 'resume')).not.toContain('Only the user')
    expect(w.shims.filter(argv => argv.includes('resume')).length).toBe(1)
  })

  for (const surface of ['terminal', 'desktop'] as const) {
    test(`the row stops only on the second press, on ${surface}`, async ($, on) => {
      on('ui.toast', () => ({ value: undefined }))
      const w = session(on, { ...RAN, answers: served('active') })
      await $.command.run({ command: 'swarm-pause', args: '' } as never)
      await w.clock.settle()
      const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'AbovePrompt', surface, props: BAND_PROPS } as never)
      expect(await ui.find({ type: 'Text', text: /SWARM/ })).toBeDefined()
      expect(await ui.find({ key: 'swarm-row-resume' })).toBeUndefined()
      const label = JSON.stringify(await ui.find({ key: 'swarm-open' }))
      expect(label).toContain('SWARM')
      expect(label).not.toContain('⌬')
      expect(await ui.find({ type: 'Text', text: /⌬/ })).toBeDefined()
      await ui.press({ key: 'swarm-row-stop' })
      await w.clock.settle()
      expect(w.shims.some(argv => argv.includes('stop'))).toBe(false)
      await ui.press({ key: 'swarm-row-stop' })
      await w.clock.settle()
      expect(w.shims.filter(argv => argv.includes('stop')).length).toBe(1)
      await ui.unmount()
    })
  }

  const waitingRun = (questions: unknown[]) => ({
    '': { repo: CWD, generated_at: '', runs: [{ run: { run_id: 3, state: 'active', ended_at: null }, agents: [], waiting: { questions, findings: [], paused: null, permissions: [] } }] },
  })

  for (const surface of ['terminal', 'desktop'] as const) {
    test(`the row says something needs the user and opens the panel, on ${surface}`, async ($, on) => {
      const openedPanes: string[] = []
      on('ui.toast', () => ({ value: undefined }))
      on('ui.open', (_$, e) => {
        openedPanes.push(String((e as { id?: unknown }).id))
        return { value: { isPlaced: true } }
      })
      const w = session(on, { ...RAN, answers: waitingRun([{ directive_id: 7, question: 'Which branch?', asked_at: 'T' }]) })
      await $.command.run({ command: 'swarm-pause', args: '' } as never)
      await w.clock.settle()
      const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'AbovePrompt', surface, props: BAND_PROPS } as never)
      expect(JSON.stringify(await ui.find({ key: 'swarm-asks' }))).toContain('needs you')
      await ui.press({ key: 'swarm-asks' })
      await w.clock.settle()
      expect(openedPanes).toEqual(['swarm-run'])
      await ui.unmount()
    })
  }

  test('a new request sends one Claude Code push notification', async ($, on) => {
    const pushed: string[] = []
    on('ui.toast', () => ({ value: undefined }))
    mock.store(on)
    on('tool.call', { tool: 'PushNotification' }, (_$, e) => {
      pushed.push(String((e as { message?: unknown }).message))
      return { result: { message: '', pushSent: true } } as never
    })
    const w = session(on, { ...RAN, answers: waitingRun([{ directive_id: 7, question: 'Which branch?', asked_at: 'T' }]) })
    await $.command.run({ command: 'swarm-pause', args: '' } as never)
    await w.clock.settle()
    await $.command.run({ command: 'swarm-pause', args: '' } as never)
    await w.clock.settle()
    expect(pushed).toEqual(['sentinel-swarm needs you: asks you (directive 7)'])
  })

  test('the row totals working agents, background tasks and tasks left', async ($, on) => {
    on('ui.toast', () => ({ value: undefined }))
    const agents = [
      agent({ agent_id: 'a', background: 2, task: task({ id: 'file:1', state: 'active', status: 'active' }) }),
      agent({ agent_id: 'b', name: 'coder-b', session: 'idle', testing: true, background: 1, task: null, tasks: [] }),
      agent({ agent_id: 'c', name: 'coder-c', session: 'idle', task: null, tasks: [] }),
    ]
    const w = session(on, { ...RAN, answers: { '': { repo: CWD, generated_at: '', runs: [runView({ agents })] } } })
    await $.command.run({ command: 'swarm-pause', args: '' } as never)
    await w.clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'AbovePrompt', surface: 'terminal', props: BAND_PROPS } as never)
    expect((await ui.find({ type: 'Text', text: /agents/ }))?.text).toBe('2 agents')
    expect((await ui.find({ type: 'Text', text: /bg/ }))?.props.color).toBe('suggestion')
    expect((await ui.find({ type: 'Text', text: /bg/ }))?.text).toBe('3 bg')
    expect((await ui.find({ type: 'Text', text: /task/ }))?.text).toBe('1 task left')
    await ui.unmount()
  })

  test('the row has no warning when nothing waits', async ($, on) => {
    on('ui.toast', () => ({ value: undefined }))
    const w = session(on, { ...RAN, answers: waitingRun([]) })
    await $.command.run({ command: 'swarm-pause', args: '' } as never)
    await w.clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'AbovePrompt', surface: 'terminal', props: BAND_PROPS } as never)
    expect(await ui.find({ key: 'swarm-open' })).toBeDefined()
    expect(await ui.find({ key: 'swarm-asks' })).toBeUndefined()
    await ui.unmount()
  })

  test('the row reads the snapshot without task lists', async ($, on) => {
    const w = session(on, { ...RAN, answers: served('active') })
    await $.command.run({ command: 'swarm-pause', args: '' } as never)
    await w.clock.settle()
    expect(w.urls.some(url => url.includes('/panel'))).toBe(true)
    expect(w.urls.some(url => url.includes('todos'))).toBe(false)
  })

  test('a paused run offers resume and no pause', async ($, on) => {
    const w = session(on, { ...RAN, answers: served('paused') })
    await $.command.run({ command: 'swarm-pause', args: '' } as never)
    await w.clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'AbovePrompt', surface: 'terminal', props: BAND_PROPS } as never)
    expect(await ui.find({ key: 'swarm-row-resume' })).toBeDefined()
    expect(await ui.find({ key: 'swarm-row-pause' })).toBeUndefined()
    await ui.unmount()
  })

  test('the pane lists each agent task list inside its run, under the phases', async ($, on) => {
    on('ui.open', () => ({ value: { isPlaced: true } }))
    const node = { agent_id: 'c1', name: 'coder-a', role: 'coder', task: null, tasks: [], children: [], todos: [{ id: '1', subject: 'Write the file', status: 'in_progress' }] }
    const answers = { '': { repo: CWD, generated_at: '', runs: [{ run: { run_id: 3, state: 'active', ended_at: null }, agents: [node], counts: {} }] } }
    const w = session(on, { ...RAN, answers })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await w.clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS_TASKS } as never)
    await ui.press({ key: 'tasks:3' })
    await w.clock.settle()
    expect(await ui.find({ key: 'run:3' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /Write the file/ })).toBeDefined()
    expect(await ui.find({ key: 'swarm-row-pause' })).toBeDefined()
    await ui.unmount()
  })

  test('the settings tab reads the settings and writes a model choice', async ($, on) => {
    on('ui.open', () => ({ value: { isPlaced: true } }))
    const roles = [{ role: 'coder', models: ['sonnet'], effort: 'medium' }]
    const settings = { roles, model_choices: ['opus', 'sonnet'], efforts: ['medium', 'default'], parallelism_cap: 16, cap_default: true }
    const w = session(on, { shim: { exitCode: 0, stdout: JSON.stringify(settings) }, serverDown: true })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await w.clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS_TASKS } as never)
    await ui.press({ key: 'tab-settings' })
    await w.clock.settle()
    await ui.press({ key: 'set:coder:model:opus' })
    await w.clock.settle()
    const wrote = w.shims.find(argv => argv.includes('--models'))
    expect(wrote?.slice(wrote.indexOf('--role'))).toEqual(['--role', 'coder', '--models', 'sonnet,opus'])
    await ui.unmount()
  })

  test('the settings tab spaces its choices and resets a role from its header', async ($, on) => {
    on('ui.open', () => ({ value: { isPlaced: true } }))
    const roles = [{ role: 'coder', models: ['haiku'], effort: 'low' }, { role: 'lead', models: ['sonnet'], effort: 'low' }]
    const settings = { roles, model_choices: ['opus', 'sonnet'], efforts: ['low', 'medium', 'default'], parallelism_cap: 16, cap_default: true }
    const w = session(on, { shim: { exitCode: 0, stdout: JSON.stringify(settings) }, serverDown: true })
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await w.clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS_TASKS } as never)
    await ui.press({ key: 'tab-settings' })
    await w.clock.settle()
    expect(await ui.find({ key: 'set:coder:effort:default' })).toBeUndefined()
    expect((await ui.find({ key: 'role-head:coder' }))?.props.justifyContent).toBe('space-between')
    expect((await ui.find({ key: 'role-models:coder' }))?.props.gap).toBe(1)
    expect((await ui.find({ key: 'role-efforts:coder' }))?.props.gap).toBe(1)
    expect((await ui.find({ key: 'set:lead' }))?.props.marginTop).toBe(1)
    expect((await ui.find({ key: 'set:coder:model:opus' }))?.text).toBe('  opus  ')
    const texts = (await ui.findAll({ type: 'Text' })).map(found => found.text)
    const at = (needle: string) => texts.findIndex(text => text.includes(needle))
    expect(at('Changes apply')).toBeLessThan(at('Sessions at once'))
    expect(at('Sessions at once')).toBeLessThan(at('coder'))
    expect((await ui.find({ key: 'cap-head' }))?.props.justifyContent).toBe('space-between')
    expect((await ui.findAll({ type: 'Button' })).map(found => found.text).filter(text => /^\s+[-+]\s+$/.test(text))).toEqual(['   -   ', '   +   '])
    expect((await ui.find({ key: 'cap-row' }))?.text).toMatch(/- +16 +\+/)
    expect((await ui.find({ key: 'panel-header' }))?.props.marginBottom).toBe(1)
    await ui.press({ key: 'set:coder:reset' })
    await w.clock.settle()
    const wrote = w.shims.find(argv => argv.includes('--reset'))
    expect(wrote?.slice(wrote.indexOf('--role'))).toEqual(['--role', 'coder', '--reset'])
    await ui.unmount()
  })

  test('is refused on the turn a Stop block continues', async ($, on) => {
    const w = session(on, { ...RAN, answers: { stop: { decision: 'block', reason: 'hand off your file' } } })
    await start($)
    await user($, 'composer')
    await user($, 'composer')
    await $.classic.Stop({ session_id: 'sess-lead', cwd: CWD, transcript_path: 't.jsonl' } as never)
    expect(await call($, 'resume')).toContain('Only the user')
    expect(w.shims.some(argv => argv.includes('resume'))).toBe(false)
  })
})

describe('setup that runs by itself', () => {
  const settings = (path: string) => path === `${CWD}/.claude/settings.json`

  function repo(on: On, files: (path: string) => string | undefined, stdout: string | ((argv: readonly string[]) => string)) {
    const toasts: string[] = []
    const ran: string[][] = []
    on('session.cwd', () => ({ value: CWD }))
    on('ui.toast', (_$, e) => {
      toasts.push(e.text)
      return { value: undefined }
    })
    const clock = mock.clock(on, { now: 1_000 })
    on('fs.read', (_$, e) => {
      const path = hostPath(e.path)
      if (path.endsWith('/.claude-plugin/plugin.json')) return { value: JSON.stringify({ version: '9.9.9' }) }
      const found = files(path)
      if (found === undefined) throw new Error(`ENOENT: ${e.path}`)
      return { value: found }
    })
    on('process.run', (_$, e) => {
      ran.push([...e.argv])
      return { value: { ...RAN_OK, exitCode: 0, stdout: typeof stdout === 'string' ? stdout : stdout(e.argv) } }
    })
    on('session.start', (_$, e) => ({ cwd: e.cwd }))
    on('command.register', () => ({ value: undefined }))
    on('tool.register', () => ({ value: undefined }))
    on('http.fetch', () => {
      throw new Error('connection refused')
    })
    return { clock, toasts, ran }
  }

  test('runs setup on a repo that enables the plugin and has no record', async ($, on) => {
    const w = repo(on, path => (settings(path) ? '{"enabledPlugins":{"sentinel-swarm@alexk413x":true}}' : undefined), '{"first":true,"needs_commands":true}')
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    await w.clock.settle()
    expect(w.ran.filter(argv => argv.includes('--auto')).length).toBe(1)
    expect(w.toasts.join(' ')).toContain('set up this repo')
  })

  test('does nothing on a repo that does not use the plugin', async ($, on) => {
    const w = repo(on, () => undefined, '')
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    await w.clock.settle()
    expect(w.ran.some(argv => argv.includes('--auto'))).toBe(false)
  })

  test('does nothing when this version set the repo up', async ($, on) => {
    const w = repo(on, path => (path === `${CWD}/.sentinel-swarm/setup-version` ? '9.9.9\n' : undefined), '')
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    await w.clock.settle()
    expect(w.ran.some(argv => argv.includes('--auto'))).toBe(false)
  })

  test('draws the row once setup has written the records', async ($, on) => {
    let written = false
    const files = (path: string) => {
      if (settings(path)) return '{"enabledPlugins":{"sentinel-swarm@alexk413x":true}}'
      return written && path === `${CWD}/.sentinel-swarm/hook.py` ? '' : undefined
    }
    const w = repo(on, files, argv => {
      if (!argv.includes('--auto')) return '{"repo":"/host","generated_at":"","runs":[]}'
      written = true
      return '{"first":true}'
    })
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    await w.clock.settle()
    const props = { hasSurvey: false, isCollapsed: false, isWorking: false, maxRows: 20, bodyColumns: 80, scroll: { offset: 0, bodyRows: 19 }, view: {} }
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'AbovePrompt', surface: 'terminal', props } as never)
    expect(await ui.find({ type: 'Text', text: /SWARM/ })).toBeDefined()
    await ui.unmount()
  })
})

test('an agent label names the model that answered, and says when none has', () => {
  expect(modelLabel('claude-opus-5-6')).toBe('opus')
  expect(modelLabel('qwen/qwen4-35b-a3b')).toBe('qwen/qwen4-35b-a3b')
  expect(modelLabel('local/my-opus-merge')).toBe('local/my-opus-merge')
  expect(modelLabel('qwen3.5-27b-claude-4.6-opus-distilled')).toBe('qwen3.5-27b-claude-4.6-opus-distilled')
  expect(modelLabel('us.anthropic.claude-sonnet-5-6')).toBe('sonnet')
  expect(modelLabel(null)).toBe('model pending')
})


describe('the testing mark, the background task count, and the help tab', () => {
  const PANE_PROPS = { title: 'Swarm', isFocused: false, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 40 }, view: {} } as const

  async function panelOf($: Engine, on: On, coder: Partial<PanelAgent>) {
    const base = runView()
    const oracle = base.agents[0] as PanelAgent
    const view = { ...base, agents: [{ ...oracle, session: 'idle' as const, children: [agent(coder)] }] }
    const snapshot: PanelSnapshot = { repo: CWD, generated_at: '', runs: [view] }
    const clock = mock.clock(on, { now: 1_000 })
    on('session.start', (_$, e) => ({ cwd: e.cwd }))
    on('session.cwd', () => ({ value: CWD }))
    on('tool.register', () => ({ value: { name: '' } }) as never)
    on('command.register', () => ({ value: undefined }))
    on('ui.open', () => ({ value: { isPlaced: true } }))
    on('ui.panes', () => ({ value: [{ id: 'swarm-run' }] }) as never)
    on('process.run', (_$, e) => ({ value: { ...RAN_OK, exitCode: 0, stdout: e.argv[0] === 'claude' ? '[]' : JSON.stringify(e.argv.includes('configure') ? { roles: [], model_choices: [], efforts: [], parallelism_cap: 16, cap_default: true } : snapshot) } }))
    await $.tool.call({ tool: 'mcp__sentinel-swarm__open_panel', repo: CWD } as never)
    await clock.settle()
    const ui = await $.ui.mount({ plugin: 'sentinel-swarm', component: 'Pane', requestId: 'swarm-run', surface: 'terminal', props: PANE_PROPS } as never)
    await $.session.start({ cwd: CWD, source: 'startup' } as never)
    await clock.settle()
    return { ui, clock }
  }

  test('testing turns a half circle and wins over idle and parked only', () => {
    const testing = agent({ testing: true, session: 'idle' })
    expect([0, 1, 2, 3, 4].map(beat => mark(testing, false, beat)[0])).toEqual(['◐', '◓', '◑', '◒', '◐'])
    expect(mark(agent({ testing: true, parked: true }))[0]).toBe('◐')
    expect(mark(agent({ testing: true, state: 'parked' }))[0]).toBe('◐')
    expect(mark(testing, true)[0]).toBe('⚠')
    expect(mark(agent({ testing: true, queued: true, session: null }))[0]).toBe('○')
    expect(mark(agent({ testing: true, ended_at: '2026-10-28T01:00:00Z' }))[0]).toBe('·')
    expect(mark(agent({ testing: true, session: 'gone' }))[0]).toBe('✕')
    expect(mark(agent({ testing: true, parked: true, session: 'gone' }))[0]).toBe('◐')
    expect(dimmed(agent({ testing: true, parked: true, session: 'gone' }))).toBe(false)
  })

  test('a testing agent turns one step every half second, even with no agent working', async ($, on) => {
    const { ui, clock } = await panelOf($, on, { testing: true, session: 'idle' })
    const frames = async () => (await ui.findAll({ type: 'Text', text: /^[◐◓◑◒] $/ })).map(found => found.text)
    const seen = [await frames()]
    for (let step = 0; step < 4; step++) {
      await clock.advance(500)
      seen.push(await frames())
    }
    expect(seen).toEqual([['◐ '], ['◓ '], ['◑ '], ['◒ '], ['◐ ']])
    await ui.unmount()
  })

  test('a working agent keeps each circle for a full second', async ($, on) => {
    const { ui, clock } = await panelOf($, on, {})
    const dots = async () => (await ui.findAll({ type: 'Text', text: /^[●○] $/ })).map(found => found.text)
    const seen = [await dots()]
    for (let step = 0; step < 4; step++) {
      await clock.advance(500)
      seen.push(await dots())
    }
    const [filled, , hollow] = seen
    expect(hollow).not.toEqual(filled)
    expect(seen).toEqual([filled, filled, hollow, hollow, filled])
    await ui.unmount()
  })

  test('the background task count follows the title, and nothing shows for none', async ($, on) => {
    const { ui } = await panelOf($, on, { background: 2 })
    const counts = await ui.findAll({ type: 'Text', text: /^ \d+$/ })
    expect(counts.map(found => [found.text, found.props.color])).toEqual([[' 2', 'suggestion']])
    await ui.unmount()
  })

  test('no hover pop-up, and the open card starts with the model and effort', async ($, on) => {
    const { ui, clock } = await panelOf($, on, { model: 'claude-opus-5-6', effort: 'medium' })
    expect(await ui.find({ type: 'Text', text: /medium effort/ })).toBeUndefined()
    await ui.press({ key: 'run:3/oracle/coder-a' })
    await clock.settle()
    const facts = (await ui.findAll({ type: 'Text' })).map(found => found.text).filter(text => text.includes('medium effort'))
    expect(facts).toEqual(['coder · opus · medium effort'])
    await ui.unmount()
  })

  test('the help tab moves the busy and testing symbols, and the settings tab has no legend', async ($, on) => {
    const { ui, clock } = await panelOf($, on, {})
    await $.session.start({ source: 'startup', cwd: CWD } as never)
    await ui.press({ key: 'tab-settings' })
    await clock.settle()
    expect(await ui.find({ key: 'legend' })).toBeUndefined()
    await ui.press({ key: 'tab-help' })
    await clock.settle()
    const busy = async () => (await ui.find({ key: 'help:agent:●○' }))?.text.slice(0, 1)
    const testing = async () => (await ui.find({ key: 'help:agent:◐◓◑◒' }))?.text.slice(0, 1)
    const first = [await busy(), await testing()]
    expect(first).toEqual(['●', '◐'])
    await clock.advance(1_000)
    await clock.settle()
    expect(await busy()).toBe('○')
    await clock.advance(500)
    await clock.settle()
    expect(await testing()).not.toBe(first[1])
    await ui.unmount()
  })

  test('the help tab lists every symbol, and the run tab has no legend', async ($, on) => {
    const { ui, clock } = await panelOf($, on, {})
    expect(await ui.find({ type: 'Text', text: /waiting on you ✉ unread/ })).toBeUndefined()
    expect(await ui.find({ type: 'Text', text: /dimmed: ended or not started/ })).toBeUndefined()

    await ui.press({ key: 'tab-help' })
    await clock.settle()
    for (const symbol of ['agent:●○', 'agent:○', 'agent:◐◓◑◒', 'agent:⏸', 'agent:✕', 'agent:·', 'agent:⚠', 'work:○', 'work:●', 'work:✓', 'work:!', 'row:✉', 'row:↯', 'row:2', 'row:(3)', 'row:▾▸']) {
      expect(await ui.find({ key: `help:${symbol}` })).toBeDefined()
    }
    const text = (await ui.findAll({ type: 'Text' })).map(found => found.text).join('\n')
    for (const said of ['Read Directive #', 'and solve the issue there', 'None of them sends it', 'Allow', 'Deny', 'two presses', '⚠ needs you', 'push notification']) {
      expect(text).toContain(said)
    }
    expect(await ui.find({ key: 'run:3' })).toBeUndefined()
    await ui.unmount()
  })
})

describe('compacting a session that waits', () => {
  function compacting($: Engine, on: On, tokens: number | undefined, answers: Options['answers'] = { compact_check: { instructions: 'keep the ids' } }) {
    const compactions: (string | undefined)[] = []
    const prompts: string[] = []
    on('session.usage', () => ({ value: { startedAt: 0, rateLimits: [], context: { window: 200_000, tokens } } }) as never)
    on('session.compact', async (_$, e) => {
      compactions.push(e.instructions)
      await $.classic.PreCompact({ trigger: 'manual' } as never)
      return { messages: [{ role: 'user', text: 'summary', toolUses: [] }] }
    })
    on('classic.PreCompact', () => ({}))
    on('turn.complete', (_$, e) => ({ text: e.answer }))
    on('prompt.submit', (_$, e) => {
      prompts.push(e.text)
      return { text: e.text }
    })
    return { w: world(on, { answers }), compactions, prompts }
  }

  const ended = ($: Engine, extra: object = {}) =>
    $.turn.complete({ answer: 'done', durationMs: 1, isAborted: false, turnId: 't1', reason: 'answer', ...extra } as never)

  for (const role of ['lead', 'manager', 'oracle']) {
    test(`a ${role} compacts after its turn when the ledger says to`, async ($, on) => {
      const { w, compactions } = compacting($, on, 160_000)
      await start($, `swarm-${role}`)
      await ended($)
      expect(compactions).toEqual([])
      await w.clock.advance(2_000)
      expect(compactions).toEqual(['keep the ids'])
      expect(w.posts.find(p => p.event === 'compact_check')?.body.context_tokens).toBe(160_000)
      expect(w.posts.find(p => p.event === 'pre_compact')?.body.planned).toBe(true)
    })
  }

  for (const agentType of ['swarm-coder', 'swarm-driver', 'general-purpose']) {
    test(`a ${agentType} session is never compacted`, async ($, on) => {
      const { w, compactions } = compacting($, on, 160_000)
      await start($, agentType)
      await ended($)
      await w.clock.advance(2_000)
      expect(compactions).toEqual([])
      expect(w.events()).not.toContain('compact_check')
    })
  }

  test('an interrupted turn, a subagent turn, and a session with no reading are left alone', async ($, on) => {
    const { w, compactions } = compacting($, on, undefined)
    await start($)
    await ended($, { reason: 'aborted', isAborted: true })
    await ended($, { agentId: 'sub-1' })
    await ended($)
    await w.clock.advance(2_000)
    expect(compactions).toEqual([])
    expect(w.events()).not.toContain('compact_check')
  })

  test('a ledger that does not ask leaves the conversation, and an automatic compaction is not planned', async ($, on) => {
    const { w, compactions } = compacting($, on, 160_000, {})
    await start($)
    await ended($)
    await w.clock.advance(2_000)
    expect(compactions).toEqual([])
    await $.classic.PreCompact({ trigger: 'auto' } as never)
    expect(w.posts.find(p => p.event === 'pre_compact')?.body.planned).toBe(false)
  })
})
