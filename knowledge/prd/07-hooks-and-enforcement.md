# Hooks and enforcement

## Where the hooks live

- The plugin's mod, `hooks/register.tsx`, is the only transport for the ledger hooks.
  `hooks/hooks.json` names it under `modules`. The role files
  (`.claude/agents/swarm-<role>.md`) carry no `hooks` frontmatter. See "The mod" below.
- `hooks/hooks.json` carries no command hooks. The mod acts only in a swarm role
  session, so no hook runs twice. Setup removes any ledger command hook (`hook.py hook
  <event>`) it finds in a role file. See "Setup" in
  [11-setup-and-settings.md](11-setup-and-settings.md).
- The mod is plugin code. A user cannot edit it from the project; the user can only
  disable the plugin, which also stops its setup. The ledger tools' gates apply
  whatever the files say.
- A session in which the plugin does not load has no mod, so no hook gates it. Two
  guards stop that case. The launcher refuses to start the Oracle unless `claude plugin
  list` shows sentinel-swarm enabled. The ledger refuses `run_start` and `brief_ack`
  from a session the mod never checked in for. See "Launch" in
  [11-setup-and-settings.md](11-setup-and-settings.md) and "The mod check-in" below.

The mod runs one function hook per row, in a swarm role session only. The first column
is the Claude Code event the hook subscribes to (`classic.<Event>` or `tool.call`), not
a command hook in a role file; the matcher is the tool name the hook filters on.

| Claude Code event (mod hook) | Matcher | Ledger hook event | Roles |
|---|---|---|---|
| `SessionStart` | all | `session_start` | all |
| `PreToolUse` | `Agent` | `pre_agent` | all |
| `PreToolUse` | `AskUserQuestion` | `pre_ask` | all |
| `PreToolUse` | `Write\|Edit\|MultiEdit\|NotebookEdit` | `pre_write` | all |
| `PreToolUse` | `Bash\|PowerShell` | `pre_shell` | all |
| `PreToolUse` | `Monitor` | `pre_monitor` | all |
| `PreToolUse` | `SendMessage` | `pre_send_message` | all |
| `PreToolUse` | `Skill` | `pre_skill` | Driver |
| `PreToolUse` | `mcp__swarm-ledger__.*` | `pre_ledger` | all |
| `tool.check` (mod hook) | Claude Code's own `ask` that a person would answer | `permission_request`, `permission_wait`, `permission_close` | all |
| `PostToolUse` | `SendMessage\|PushNotification\|Monitor\|Write\|Edit\|MultiEdit\|NotebookEdit` | `post_any` | all |
| `PostToolUse` | all, posted without waiting | `post_activity` | all |
| `PostToolUse` | `Bash\|PowerShell` | `post_shell` | Coder |
| `Elicitation` | all | none: the mod refuses it itself | all |
| `PreCompact` | all | `pre_compact` | all |
| `Stop` | all | `stop` | all |
| `SessionEnd` | all | `session_end` | all |

## The shim

`.sentinel-swarm/hook.py` is a standard-library shim that setup copies from
`templates/hook_shim.py`. The mod runs it as its fallback, as
`python3 .sentinel-swarm/hook.py hook <event>` and then `python …`. The MCP launcher
runs `hook.py mcp`, and the watchdog listener runs `hook.py watch`. No role file runs
it as a command hook. It has these commands:

- `hook <event>` posts the hook input to the running ledger server at
  `POST /hook/<event>`, on the port in `.sentinel-swarm/server.json`, with the repo
  root in the `X-Sentinel-Swarm-Repo` header and the token from
  `.sentinel-swarm/http-token` as `Authorization: Bearer <token>`, and prints the
  answer. See "The hook route" in [06-ledger-server.md](06-ledger-server.md). It falls
  back when there is no `server.json`, no token that matches `[A-Za-z0-9_-]{32,128}`,
  the connection is not accepted within 0.25 seconds, no answer comes
  within 10 seconds (40 for `stop` and `session_end`), or the answer is not a 200 that
  carries the repo header. The fallback runs the install that `plugin_root` in
  `server.json` names, when that folder holds `mcp/launch/ledger.py`, so it runs the
  code the server runs after an upgrade. Otherwise it finds the sentinel-swarm install
  for this repo in `~/.claude/plugins/installed_plugins.json`, from any marketplace
  (scope `local`, then `project`, each with a matching `projectPath`, then `user`, then
  any other entry whose `installPath` exists), and runs
  `<python> -I -S <installPath>/mcp/launch/ledger.py hooks <event>` on the base
  interpreter that runs the shim, with stdin and stdout passed through. Both paths print
  the same bytes. See "How the ledger runs" in
  [11-setup-and-settings.md](11-setup-and-settings.md).
- For `post_activity`, the shim adds `sentinel_swarm_fired_at`, the time the hook
  fired, to the hook input.
- `mcp <plugin_id> <server>` starts another plugin's MCP server the same way, from its
  `.mcp.json`, then its manifest's `mcpServers` (an inline object, a path inside the plugin
  to a file such as `mcp/claude.mcp.json`, or a list of either; the first source that names
  the server wins, and a path outside the plugin is an error), with
  `${CLAUDE_PLUGIN_ROOT}` and `${VAR:-default}` expanded in the command, the arguments,
  and the `env` values. When it cannot find the server or its command, it writes the
  reason to stderr and exits 1. A plugin that names its own relay there shares its
  server through that relay. See "Plugin servers" in
  [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).
- `watch` runs `mcp/launch/ledger.py watch` and passes each line through with no
  timeout. `watch`, and `mcp` for sentinel-swarm, choose the install the way the fallback
  does: the `plugin_root` in `server.json` first, then the registry. `mcp` for another
  plugin uses the registry only.

When the server does not answer and then the registry, the install, Python, or the
ledger hook fails, or the two paths together run longer than 50 seconds, a gating event (`pre_agent`, `pre_write`, `pre_shell`, `pre_monitor`,
`pre_send_message`, `pre_skill`, `pre_ledger`) answers `deny` with the reason, and every event adds
a `systemMessage` that says to run `/sentinel-swarm:setup`. The shim exits 0.

## The mod

`hooks/register.tsx` runs the ledger hooks inside the session's own Claude Code
process. It posts the hook input as JSON to the `POST /hook/<event>` route, with the
token and the repo header, and maps the answer onto the function-hook result. A post
costs the server's own time plus a few milliseconds; the shim's process costs about
380 to 770 ms more (see [13-platform-facts.md](13-platform-facts.md)).

- **Which sessions.** At `classic.SessionStart` the mod takes every session whose
  `agent_type` is `swarm-<role>` on the main thread (no `agent_id`, so not a subagent).
  A `SessionStart` that carries an `agent_id` is ignored. A later `SessionStart` of the
  adopted session id with no `swarm-<role>` `agent_type` (after a compact or a clear)
  keeps the session; only a different session id without a role ends the adoption.
  It keeps the session id, the transcript path, the folder, and the role in `$.state`,
  so a reload of the module keeps them. Every hook returns `next(e)` at once in any
  other session. The mod does not read the role file.
- **Gates.** A `tool.call` hook per gating event (`pre_agent`, `pre_ask`, `pre_write`,
  `pre_shell`, `pre_monitor`, `pre_send_message`, `pre_skill` for the Driver,
  `pre_ledger`) posts the classic `PreToolUse` input, with `agent_id` set to the
  loop's id for a subagent's call, and with `session_id` still the parent session's. A
  subagent is gated as its parent session's agent: for a Write, shell, or Skill call,
  the ledger resolves an unknown `agent_id` through `session_id`, so a Driver's
  subagents write no project file, run only the build commands, and cannot call
  `map-explore` before `map-test`. `pre_ledger` does not do this and stamps the
  subagent's own id, so a subagent is never stamped as its parent. A `deny` answer becomes `{ deny }`; an
  `updatedInput` answer rewrites the call's arguments, which is how `pre_ledger`
  stamps `agent_id`. A `tool.call` hook runs before Claude Code's permission check and
  its prompt, so a deny returns to the agent at once in every permission mode,
  `bypassPermissions` included, and no prompt waits for agent view. The mod's own
  `$.session.send` runs as a `SendMessage` call
  through these hooks, addressed to the target's `uds:` pipe and not to a session
  name, so `pre_send_message` would refuse it. The `SendMessage` gate passes a call
  whose `message` is a wake-up text the mod is sending at that moment: the ledger
  ran the recipient check when it listed that wake-up.
- **Fail closed.** The mod reads `server.json` and `http-token` once per repo and keeps
  them in memory. When the post fails (no `server.json`, no valid token, no 200 with
  the repo header, or no answer within 10 s), it reads both again, and posts once more
  if the port or token changed (a restarted server). Otherwise the mod runs the shim itself, `python3`
  then `python .sentinel-swarm/hook.py hook <event>`, which tries the server and then
  runs the hook through `mcp/launch/ledger.py` on the base interpreter. When neither
  answers, a gate denies with "sentinel-swarm cannot check this call: <reason>; run
  /sentinel-swarm:setup". The reason is the exit status and last stderr line of the first
  interpreter that ran; the Microsoft Store's Python stub counts as not running. It is a
  failed-to-start error only when no interpreter ran, so a missing `python` does not hide
  why `python3` failed. Each gate also carries a `.catch`
  that denies when the hook throws or outruns its budget. The server's own answer to a
  gating event that crashed is the same deny (see "A broken gating hook denies" below),
  so the mod maps it to `{ deny }` like any other.
- **Other events.** `classic.SessionStart` adds the answer's `additionalContext`;
  `classic.Stop` maps `decision: block` to `block`; `classic.PostToolUse` posts
  `post_any` and waits for it after the tools `post_any` covers, posts `post_activity`
  without waiting after every other tool, with `sentinel_swarm_fired_at`, and posts
  `post_shell` for a Coder's shell; `classic.PreCompact` and `classic.SessionEnd`
  post theirs. `turn.complete` posts `compact_check` for an Oracle, Manager, or Lead and
  calls `$.session.compact` when the answer asks for it. A failed post here allows, as a failed shim does. Every payload
  carries `sentinel_swarm_transport: "mod"`.
- **MCP elicitations.** The mod's `classic.Elicitation` hook blocks every elicitation an
  MCP server raises in a swarm role session, and posts nothing to the ledger. No user
  sits at a role session, and no agent approves its own request. In any other session
  the hook returns `next(e)`, so the user gets the dialog as without the plugin; its
  `.catch` does the same. Live on Claude Code 2.1.332 (2026-11-26), with a test server
  whose tool raises a form elicitation and returns the answer: in a `swarm-coder`
  session with the mod, the server received `{"action": "decline"}`, and the debug log
  read "Elicitation resolved by hook: action=decline". The asking tool then returned
  whatever its server makes of a decline. The same role session without the mod, and a
  session with the mod and no role, both received `{"action": "cancel"}`, Claude Code's
  own answer in a session with no user. The block's reason text reaches neither the
  model nor the server, so the agent learns the rule from the `swarm-protocol` skill:
  it asks its parent with `message_post`, and the Oracle asks the user with `user_ask`.
  A mod hook for this event can only block: its result carries no accept and no
  content, so the mod cannot pass an answer from the ledger back to the server. A role
  calls only the tools its role file lists, so a server's tool that elicits is out of
  reach unless the role file names it.
- **Held permission prompts.** The mod's `tool.check` hook holds a call that Claude Code
  would ask the person about, posts `permission_request`, and long-polls
  `permission_wait` until the run panel answers it or `permission_hold_seconds` pass.
  Then it returns the panel's allow or deny, or Claude Code's own ask, and marks an
  unanswered request `expired` with `permission_close`. Its `.catch` returns Claude
  Code's verdict. See "Answering a permission prompt in the panel" in
  [17-run-panel.md](17-run-panel.md).
- **A model's SendMessage.** The mod's `session.send` hook posts `send_target` for each
  `SendMessage` the session's model makes, and sends a swarm session name to that
  session's id itself. See "Session names and SendMessage" in
  [05-sessions.md](05-sessions.md).
- **Owed wake-ups and the inbox.** The mod posts `owed` and `wake_sent` to pay the
  session's wake-ups, `self_owed` on a 15-second timer to deliver a recorded test
  result, or a wake-up unsent for 60 seconds, to its own idle session with
  `$.prompt.submit` (the poll continues while the ledger answers `running` above 0 or
  `poll: true`), and `inbox_take`, `inbox_ack`, and `inbox_release` to read the
  inbox inside a wake-up. See "Mod wake-up delivery" and "Messages" in
  [05-sessions.md](05-sessions.md).
- **The mod check-in.** The mod's `SessionStart` post carries
  `sentinel_swarm_transport: "mod"`, and the ledger records a `mod_sessions` row for the
  session. A session with no row has no mod, so no hook gates it. The ledger refuses
  `run_start` and `brief_ack` from such a session; see "What each hook does" below
  and `identity.require_mod_session`.
- **Stability.** Claude Code documents the mod API as early access that moves between
  releases. The mod facts in [13-platform-facts.md](13-platform-facts.md) hold for the
  Claude Code build and date shown with each. A guard without a `.catch` fails open, so
  every gate carries one, and so does every other hook: the `classic.*` hooks fall
  through to `next(e)`, and the `open_panel` and `swarm_status` tool handlers return an
  error result.
- **Halting the run.** The mod's `swarm_control` handler refuses a call on a turn the
  user did not start; see "Asking an agent to halt the run" in
  [11-setup-and-settings.md](11-setup-and-settings.md).
- **Tests.** `hooks/register.test.ts` runs under `claude plugin test .`.

## Rules every ledger hook follows

- A hook blocks by printing a JSON decision and exiting 0. It never uses exit code 2.
- A broken gating hook denies. When the handler of a gating event (`pre_agent`,
  `pre_write`, `pre_shell`, `pre_monitor`, `pre_send_message`, `pre_skill`, `pre_ledger`)
  raises, `swarm_ledger.hooks` writes one line to stderr and answers a `PreToolUse` deny
  with "sentinel-swarm cannot check this call: <error>; run /sentinel-swarm:setup". When
  the error is SQLite's locked or busy `OperationalError`, it first runs the whole
  attempt once more on a fresh ledger, and denies only when that fails too. `pre_ask`
  and every non-gating event keep the old rule: the exception is swallowed, one line goes
  to stderr, and the answer is empty, which allows. The set of gating events lives in
  `swarm_ledger.hooks`; the shim template keeps its own copy, and a test holds the two
  equal. The ledger connection closes on every path.
- A hook that runs outside the server is recorded. `mcp/launch/ledger.py hooks <event>`
  is the fallback's entry: the shim runs it only when the server gave no answer. It calls
  `run_event` with `fallback=True`, which writes an `agent_events` row with `to_state`
  `hook_fallback` and the hook event as its reason, for the live agent of the hook's
  `session_id`, before the handler runs. A subagent's call counts for its session's
  agent. A session the ledger does not know records nothing, and so does a hook the
  server answers. The retry after a locked database does not record a second row. The
  watchdog reads these rows for `hook_unreachable`; see
  [08-watchdog.md](08-watchdog.md). The marker is the entry point, not a field in the
  hook input, so a host whose `.sentinel-swarm/hook.py` predates this rule records it too,
  and a client cannot forge it through the server's hook route.
- The fallback restarts a ledger server that is down. The fallback's entry,
  `mcp/launch/ledger.py hooks <event>`, calls `hooks.restart.restart_server` after it
  wrote and flushed the hook's answer, so no answer depends on the restart: a gate
  checks the call against the database and answers exactly as it does with the server
  up, a gate that cannot check still denies, and a restart that fails writes one line
  to stderr and changes nothing else. `run_event` and the server's hook route never
  restart a server. The entry restarts only when all four hold, checked in this order:
  1. The hook's `session_id` is a live agent of the ledger and that agent's run is
     `active`. A subagent's call counts for its session's agent. A paused, finished or
     closed run, and a session the ledger does not know, restart nothing.
  2. The run has fewer than `SERVER_RESTART_LIMIT` (3) restart records.
  3. No restart record of the run is younger than `SERVER_RESTART_COOLDOWN_S` (60
     seconds), so hooks that fall back together from several agents spend one attempt.
  4. No server answers `/health` for this repo. A server that answers is never
     restarted or replaced by a hook, whatever version it reports.

  The entry then records the attempt and starts the server with `serve.spawn_server`,
  the detached start `ensure_server` uses, and does not wait for it to answer. The
  record is an `agent_events` row for the calling agent with `to_state`
  `server_restart` and the hook event as its reason. One `BEGIN IMMEDIATE` transaction
  checks rules 2 and 3 again and writes the row, so two fallbacks that run together
  cannot both claim an attempt. The row is committed before the start, so an attempt
  whose start fails still counts and the limit bounds every loop. The watchdog reports
  the record as `server_restarted` (see [08-watchdog.md](08-watchdog.md)) and the run
  report lists it (see [10-report-and-costs.md](10-report-and-costs.md)).
- Before its handler runs, every hook from a session id the ledger does not know
  re-keys a resumed agent to that id when it matches a pending resume. See "Re-keying a
  resumed session" in [05-sessions.md](05-sessions.md).
- Apart from `pre_write`'s records-folder rule, `pre_write`'s and `pre_shell`'s
  `agent_type` check for a swarm session that is not a live agent, `pre_ledger`, and
  `pre_monitor`'s `agent_type` check, a hook ignores a caller the registry does not
  know, so a non-swarm session in the same repo passes. An agent that has ended counts as unknown.

## What each hook does

- `session_start`: records a `mod_sessions` row for the session when the input
  carries `sentinel_swarm_transport: "mod"`, before it makes any other call. The ledger
  refuses `run_start` and `brief_ack` from a session with no row; see "The mod
  check-in" above. This hook's own `brief_ack` for a child passes, because the row
  exists by then. For a swarm session, it records the transcript path and sets an idle
  agent to working. For a Manager, Lead, Coder, or Driver, it also makes the start
  calls: `brief_ack` when the agent is still `registered`, then `ledger_info`,
  `brief_get`, `guidelines_get`, and, for a Manager or Lead, `run_status`, returned as
  `additionalContext` under 9,500 characters. A refused `brief_ack` comes back as the
  context. When the brief is in the context, it records `briefs.last_read_by_child_at`.
  See "Start calls" in [05-sessions.md](05-sessions.md). For the Oracle it returns
  nothing. For any other session, it reports an active or paused run; checks
  the plugin registry for codebase-kg, reports it when it is not installed, and, only
  once it is installed, reports a missing `knowledge/code_graph.db`; and adds
  `.sentinel-swarm/` to the git excludes.
- `pre_agent`: denies `Agent` to every swarm session, unconditionally, except a Driver
  session calling cartographer's `map-driver` or `map-reviewer` subagent, which it
  allows under the bare name or the plugin form (`cartographer:map-driver`,
  `cartographer:map-reviewer`). Another plugin's agent of the same name is denied.
  No override rule covers it: the rule that no role runs an arbitrary subagent
  has no legitimate exception, so `pre_agent` never calls `override_consume`.
- `pre_send_message`: denies a `SendMessage` whose `to` does not name a registered
  agent's `session_name` in the caller's own run, and lists the valid names in the
  reason. Within the run, it allows the caller's parent, children, and siblings, a
  session the caller owes an unsent wake-up, and, for the Oracle, any live agent that
  is not working; it denies any other target and lists the allowed ones. An Oracle send
  to an agent that only the last rule allows is denied unless `message` is one the
  ledger wrote for that agent, and the denial names the recorded calls. See
  "Messages" in [05-sessions.md](05-sessions.md). A caller the registry does not know,
  or one with no run yet, passes. While the run is paused, it denies every send.
- `pre_skill`: a mod gate on the `Skill` tool that applies to the Driver role only.
  For a Driver with an open exploration,
  it records `drive_requests.map_test_at` when the skill in `tool_input.skill` is
  `map-test` or `cartographer:map-test`, and denies `map-explore` or
  `cartographer:map-explore` while `map_test_at` is empty, naming `map-test`. Any other
  skill, and any other caller, passes. No override rule covers it. Claude Code fires
  `PreToolUse` with the `Skill` matcher when the model calls the tool, not when a user
  types `/skill`; the hooks reference says so, and the field name comes from the
  `Skill` tool's input schema. It has not run live. A Driver's subagent's `Skill` call is
  judged as the Driver's.
- `pre_write`: while a run is active or paused, denies anyone a write into the records
  folder, unconditionally; the records folder is the ledger's own state, so no
  override rule covers it either. Denies a write by any role but the
  Coder, and a Coder's write outside its claimed path, its test path, and the products
  claimed from its file, under `.claude/` and outside the repo included, naming the
  owner; an override of rule `write` lets one of these two writes through. The Coder's
  deny names its claimed test file as the place for a scratch helper or a throwaway
  check, run with `tests_run`, and says to write no scratch file anywhere else,
  `.claude/` included. It also denies a write from a session whose `agent_type` is
  `swarm-<role>` but that is not a live agent of the run, such as a released agent or a
  resumed session not yet re-keyed, and asks it to call `ledger_info()`, whose
  `pre_ledger` re-keys a pending resume. A subagent's write is judged as its parent
  session's agent, so a Driver's subagent writes no project file.
- `pre_ask`: while a run is active or paused, denies `AskUserQuestion` to a swarm
  session (by registry or by `agent_type`) whose `claude agents --json` entry has kind
  `background`, since nobody sees the question there and the run would wait on it. The
  deny names `user_ask(question)`. An interactive session, a session the listing does
  not show, a failed listing, and a non-swarm caller pass. No override rule covers it.
- `pre_shell`: while a run is active or paused, denies the shell to every role but the
  Coder, the Manager, and the Driver. A Coder may run a command that starts with the
  profile's test command (or a `test_command_by_path` command), build command (or a
  `build_command_by_path` command), or lint command (or a `lint_command_by_path`
  command), `git rm` of its own claimed path, test path,
  or products, or a path its claim replaces (with `-q`, `--quiet`, or `--` only), or read-only git (`status`, `diff`,
  `log`, `show`, `ls-files`) without `--output`, an abbreviation of it, or `--output` followed by `.` or `:`, since it writes a file, or `git branch` only as a listing. A listing takes the short flags `-a`, `-r`, `-v`, `-l`, `-i` and the long display, sort, format and filter flags, written in full. A bare argument is allowed only with `--list`, `-l`, `--contains`, `--no-contains`, `--merged`, `--no-merged`, or `--points-at`, which make it a pattern; without one, it creates a branch. Any other flag is denied. Both git forms run only when bash, zsh and PowerShell all pass git the words as parsed. Neither takes a `$`, backtick or parenthesis outside quotes, a `$(` or a backtick anywhere, a `$` or backtick inside double quotes, a `--%`, a comma before a dash or quote, a brace outside quotes except `@{...}` and `^{...}`, a `"` inside single quotes, or a backslash before a closing single quote. The read-only form also takes no quoted word with text after its closing quote, allows a `$` that ends a double-quoted string, and allows an empty value only as `--flag=''` or `--flag=""`. A branch listing also denies a backslash, comma, `#` or `%` outside quotes, a `$` or backtick inside double quotes, and a glob in a separate `--sort` or `--format` value.

  A glob outside quotes can match a file named like an option. In `diff`, `log`, `show` and a branch listing, it needs literal text before it that does not start with a dash, or a whole `--flag=`. In `diff`, `log` and `show`, any glob is also allowed after a `--` whose preceding word cannot take it as a value: a word that does not start with a dash, one that holds `=`, or `--cached`, `--staged`, `--stat`, `--numstat`, `--shortstat`, `--name-only`, `--name-status`, `--oneline`, `--patch` or `-p`. So write `git diff -- *.py` or `'*.py'`, not `git diff *.py`. `status` and `ls-files` have no `--output`, so their globs are not limited. A lint command or `lint_command_by_path` command that holds `{target}` is allowed
  only exactly as written, with `{target}` replaced by one of the Coder's own claimed
  paths (its file, test file, or products); a lint command without `{target}` is a
  prefix like the test and build commands. An allowed `git rm` marks the file stale, so the
  handoff needs a newer self review. When the gate denies a Coder's delete command
  (`git rm`, `rm`, `rmdir`, `rd`, `del`, `erase`, `Remove-Item`, `ri`, `unlink`), the denial
  adds that the Coder deletes with the ledger tool `file_delete(path)` on a path it owns,
  and lists those paths. A Coder and a Manager may run each named host
  command in the settings' `commands` list, exactly as
  `cd <cwd> && <interpreter> <run>`, or `<interpreter> <run>` when `cwd` is `.`, with
  whitespace folded; the Manager may run nothing else. A Driver may run only a command
  that starts with the profile's `build_command` or a `build_command_by_path` command.
  Apart from a named host command, a
  command with `;`, `&`, `|`, `<`, `>`, a backtick, a newline, or `$(` is denied. An
  override of rule `shell` lets one command through. Like `pre_write`, it denies a
  command from a session whose `agent_type` is `swarm-<role>` but that is not a live
  agent of the run. The deny says the session is not a live agent of the run, so it runs
  no shell command, and tells it to call `ledger_info()`. A session with no `swarm-`
  `agent_type` passes, and nothing changes while no run is live. A subagent's command
  is judged under its parent session's role.
- `pre_monitor`: allows exactly one `Monitor` call from a swarm session, the Oracle's
  watchdog call. It denies every other one and names the allowed call. A session not
  yet in the ledger counts as a swarm session when its `agent_type` is `swarm-<role>`.
  No override rule covers it.
- `pre_ledger`: stamps `agent_id`, and denies `override_grant` to anyone but the
  Oracle. It denies a swarm session still in state `registered` every ledger tool but
  `brief_ack` and the five tools that take no identity, and names `brief_ack`. While a
  resume is pending, it denies a swarm session it does not know every tool that takes
  an identity except `run_start`, and asks it to wait and call again. This is
  the fast path: the ledger server refuses the same calls from any client; see "Tools"
  in [06-ledger-server.md](06-ledger-server.md). On a `brief_get` whose `child_name` is the calling session's own agent name,
  it records `briefs.last_read_by_child_at`, which `handoff_submit` reads. The identity stamp itself takes no override: faking `agent_id` is what the
  stamp exists to prevent. The stamp is the hook input's `agent_id`, or
  else its `session_id`. For the five tools that take no identity (`ledger_info`,
  `brief_get`, `who_owns`, `directive_submit`, `events`), it removes `agent_id`
  instead. It answers `allow`, so a ledger call never asks for permission.
  No tool schema lists `agent_id`: the ledger server's middleware takes
  the stamped value out of the arguments. See "Tools" in
  [06-ledger-server.md](06-ledger-server.md).
- `post_any`: runs synchronously after `SendMessage`, `PushNotification`, `Monitor`,
  and the write tools, because the Stop hook and `handoff_submit` read what it records.
  It writes the heartbeat and current activity, sets an idle agent to working,
  records the transcript path, records the watchdog arm time, clears owed wake-ups on a
  `SendMessage` and then releases a Driver whose exploration is closed and that owes
  nothing more, and after a Coder's write marks its file stale, so the handoff needs a
  newer self review. On the Oracle's `PushNotification` call, it marks one owed
  notification sent, whatever the call's result, even after the run finished.
- `post_activity`: the mod posts it after every tool `post_any` does not cover and does
  not wait for the answer, so no tool call waits for it. The handler returns at once
  for the tools `post_any` covers, so the two never both run for
  one call. Otherwise it writes the heartbeat and current activity and records the
  transcript path. It sets an idle agent to working only when the agent's last move to
  `idle` came before `sentinel_swarm_fired_at`: a hook posted without waiting can land after the Stop
  hook, and the tool call it reports came before the stop. After a `Grep` or `Glob` by a
  swarm session, it writes a `graph_gaps` row: the run, the agent, the tool, the
  pattern, the path, and the first 20 result paths from `tool_response`. codebase-kg's
  own gate decides whether the search may run; this only records it. A `Bash` or
  `PowerShell` result with a `backgroundTaskId`, or an `Agent` result with status
  `async_launched`, adds one to the caller's background task count, unless
  `sentinel_swarm_fired_at` is before the Stop that last set the count.
- `post_shell`: after a Coder's shell call, lists changed paths with `git status
  --porcelain -z`, which gives NUL-separated, unquoted paths (a rename record carries
  the old path as a second field, which is skipped). A change outside the Coder's claim,
  other claimed files of the run, the records folder, and `knowledge/` is recorded as a
  `violation` event, one path per line in its reason, and posted to its Lead. There is
  no baseline of what was already changed before the command, so each stray path is
  reported once per agent: a path an earlier `violation` event of the same agent
  names is not reported again.
- `pre_compact`: adds one to the agent's `context_overflow_count`, unless the input says
  `planned: true`, and starts the regrowth measure that `compact_check` reads.
- `compact_check` (the mod's `turn.complete` hook): answers `instructions` when an Oracle,
  Manager, or Lead that waits on others is to compact. See "Compaction while waiting" in
  [05-sessions.md](05-sessions.md).
- `stop`: in an active run, it first records the number of entries in `background_tasks` that are not monitors
  as the caller's background task count. Then, for any role, when the caller owes itself
  an unsent test-result wake-up and the stop does not follow the hook's own block, marks
  it sent and blocks with its pointer. See "Test results" in
  [05-sessions.md](05-sessions.md). Then it
  records tokens and cost from the transcript, and applies the stop rules in
  [05-sessions.md](05-sessions.md). For a Manager, Lead, Coder, or Driver it blocks
  while the caller owes a wake-up or has unread messages in its run. The block names
  each owed call first and `message_inbox` last. It does not block a stop that follows
  its own block (`stop_hook_active`). It names the owed calls at once, with no wait; see
  "Wake-up delivery" in [05-sessions.md](05-sessions.md). A Driver whose exploration is closed
  and that owes nothing more is released instead of set idle. After a run finishes or
  closes, the Oracle's stop refreshes the report, then blocks while the Oracle still owes a
  `PushNotification` call.
- `send_target`: posted by the mod's `session.send` hook for a model's `SendMessage`.
  It answers the session id of the live agent of the caller's run whose session name
  is `to` without a trailing ` [<ref>]`, when `pre_send_message` would allow the send,
  and nothing otherwise. See "Session names and SendMessage" in
  [05-sessions.md](05-sessions.md).
- `permission_request`, `permission_wait`, `permission_close`: posted by the mod's
  `tool.check` hook only. `permission_request` records an open request for a live agent
  of the live run and answers its id, the hold, and the poll's wait, or nothing when
  `permission_hold_seconds` is 0. `permission_wait` answers the caller's request's state
  and note once it is not `open`, after 25 seconds, or at its expiry, which marks it
  `expired`. `permission_close` marks the caller's open request `expired` or
  `withdrawn`. See "Answering a permission prompt in the panel" in
  [17-run-panel.md](17-run-panel.md).
- `owed`, `wake_sent`, `self_owed`, `inbox_take`, `inbox_ack`, `inbox_release`: posted
  by the mod only. `owed` resumes a stopped or parked target itself before it answers,
  except the Oracle, and leaves that target out of the answer. `self_owed` marks the
  caller's self-owed wake-ups, and any wake-up to the caller unsent for 60 seconds, sent
  and answers their text, the count of its test runs still `running`, and `poll`, true
  while the caller is a live agent of an active or paused run. See "Mod wake-up delivery" and "Messages" in
  [05-sessions.md](05-sessions.md). Each ignores a caller the registry does not know.
- `session_end`: records tokens and cost and the end reason. After a run finishes or
  closes, the Oracle's `session_end` refreshes the report.

## Rule-to-enforcement map

| Rule | Enforced by |
|---|---|
| Only the Coder writes project files | `pre_write`; no write tool in the other agent files, and no shell except the Driver's, which `pre_shell` limits to the build command, and the Manager's, which `pre_shell` limits to the named host commands |
| A Coder writes only its own file and test file | `pre_write` for edit tools; `pre_shell` and `post_shell` for the shell |
| A Coder deletes only its own file, and the deletion is reviewed | `file_delete` and `pre_shell`'s `git rm` rule refuse any other path, and `pre_shell` names `file_delete` when it denies another delete command; `handoff_submit` records the deletion as the file's version |
| A generated file changes with its source | `claim_file(product_of)` gives it the source's Coder; `handoff_submit` saves its version, and `approve`, `return_work`, and `accept_incomplete` give it the source's state |
| A run step outside test, build, and lint runs only as a named host command | `pre_shell` matches the settings' `commands` exactly; `tests_run` names the command a failing test's output mentions |
| Nobody edits the records by hand | `pre_write` |
| A role starts only its own child role | `brief_create` and `agent_spawn`; `pre_agent` denies `Agent` except a Driver's cartographer subagents |
| The Oracle starts a new exploration only after every fix has finished | `drive_request` refuses while an exploration is open or a Manager, Lead, or Coder is live |
| `run_finish` needs a clean exploration or a resolved stop rule | `drive_request`, `drive_issue`, `drive_done`, and the `run_finish` gate in `drive.py` |
| A Driver that fails to load is a blocking issue | `drive_unavailable` files a `driver` directive; `drive_request` refuses while it is open, and `run_finish` refuses as for any open directive. Resolved `declined`, `drive_request` refuses for the rest of the run and the `run_finish` Driver gate passes |
| A stuck Driver's exploration can be closed | `agent_release` of the Driver abandons its open exploration, which never counts as clean |
| The Oracle is woken directly when the Driver ends an exploration or cannot load | `drive_done` and the Driver's `drive_unavailable` owe the Oracle a wake-up and do not release the Driver; the Driver's `stop` blocks until it is sent; `post_any`, `agent_resume`, or the Driver's `stop` releases the Driver once it is sent; a Driver that ignores the block twice goes idle without sending, which the watchdog reports as `driver_unsent` |
| Fixes always name their finding ids | `brief_create` refuses an Oracle brief without `finding_ids` while the run has an open finding, and an unknown finding id from any role; `brief_get`, `status_tree`, and the report show the ids and titles |
| A fix Coder works on a fresh claim | `brief_create` refuses a Coder brief whose findings were recorded after the file's claim; `brief_get` returns each finding's steps, results, and evidence |
| A Driver starts only through `drive_request` | `brief_create` refuses `child_role="driver"` |
| A node that spans files is written through the Lead | `graph_upsert` refuses a Coder's anchor outside its own file, except an added anchor on its own file or a baseline re-record on a node that spans files; a Lead's anchor on another module's claimed file; and an Oracle's anchor on any claimed file |
| A graph description fits codebase-kg's cap | `graph_upsert` refuses a description over 240 characters before codebase-kg runs |
| A replacement parent reaches the children of the agent it replaced | `brief_ack` moves the live children and briefs of an ended agent of the same name, or of the one the brief's `replaces` names, to the new agent |
| An agent under an ended parent can be released | `agent_release` lets the Oracle release an agent whose parent has ended |
| A stopped bug gets no more fixes, and its evidence reaches the user | `brief_create` and `agent_spawn` refuse a brief whose `finding_ids` name it; `drive_done` puts the evidence in the directive and the notification |
| A pattern of bugs pauses fixes in that area | `brief_create` and `agent_spawn` refuse a finding in the area while the pattern's directive is open |
| After 3 waves that fix nothing, the Oracle reports what is left | `drive_done` records the directive and the notification that list what is left; the report shows both |
| Every dimension is scored on every review | `score_record` refuses a set that leaves a dimension out |
| A model comes from the approved list | `brief_create` |
| No agent starts without a brief | `agent_spawn` and `brief_ack`, which `session_start` calls |
| No session runs without the mod's hooks | The launcher runs `claude plugin list` and refuses to start the Oracle unless sentinel-swarm shows enabled (`sessions.plugin_load_problem`); `pool.run_tool` calls `identity.require_mod_session`, which refuses `run_start` and `brief_ack` from a session with no `mod_sessions` row |
| A child does no ledger work before it binds | `server._call` refuses a `registered` session every tool but `brief_ack` and the tools that take no identity, for any client; `pre_ledger` denies the same calls first |
| No agent fakes its identity | `pre_ledger` stamps `agent_id`; the server's middleware takes it out of the arguments; every tool matches `caller` to it |
| Only the run's own sessions reach the ledger | `serve.Guard` answers 403 to a remote caller, a wrong `Host`, a foreign `Origin`, and a missing or wrong token on every path but `/health`; `session_options` sends the token only to a checked `http://127.0.0.1:<port>/mcp` URL |
| A role calls only its own ledger tools | The role file's `tools` allowlist, which names each `mcp__swarm-ledger__<tool>` in `identity.ROLE_TOOLS`; `server._call` refuses a live agent's call outside its set |
| A handoff needs passing tests and a current graph | `handoff_submit` |
| A test run outlives the tool call and no Claude Code shell runs it | `tests_run` starts the detached runner (`testrun.py`); the watchdog and server start sweep runs whose runner is gone to `abandoned` |
| Only the Oracle runs tests beyond its own files | `tests_run` refuses a `module` or `phase` target that reaches another scope's test files, and `pre_shell` allows a Coder's test command only on its own file or test file |
| A full run never collects from the repo root, and only declared skips count as clean | `tests_run` refuses a full run with `{target}` and no `full_target`; `test_run_passed` and `_CLEAN_TEST_RUN` need `skipped = allowed_skipped` |
| A phase is approved only when its build passes | the detached runner runs `build_command` and every `build_command_by_path` command after a full run's tests; `test_run_passed` and `_CLEAN_TEST_RUN` need `build_exit_code = 0` on a row with a `build_command`, and `phase_review(accepted)` reads only a full run with the profile's current build commands |
| No approval without a handoff and two sets of scores | `approve` |
| The Lead scores before it sees the Coder's scores | `score_record` refuses a Lead review after `review_compare` |
| A rule gives way only to the Oracle | `override_grant`, consumed by `pre_write` and `pre_shell` |
| An override holds for one run only | `override_consume` matches the caller's run as well as the rule, the agent name, and the target |
| The Oracle never grants itself a write or shell override | `override_grant` refuses a `target_agent_name` that names the Oracle |
| Look in the graph before writing | codebase-kg's own search gate hook |
| A staged draft is written only by a `Write` call | `pre_write` replaces `content` `draft:<id>` with the draft's text, after the claim gate, through `updatedInput`; see [05-sessions.md](05-sessions.md) |
| A message goes to an agent of the run | `message_post`; `pre_send_message` for `SendMessage` itself |
| A Manager directs a Coder only through its Lead, and the Oracle a Lead or Coder only through its Manager | `message_post` allows only the caller's parent, children, and siblings; `pre_send_message` allows those, owed wake-ups, and the Oracle's sends of ledger-written texts to its waiting agents |
| Helpers and contracts come before the files and modules that use them | `claim_file` and `module_add` record `depends_on`; `brief_create` refuses a dependent's brief until each dependency's latest brief has a contract; `brief_get` returns the contracts |
| A new Coder for a running module comes through its Manager and Lead | `brief_create` scope checks: a Manager briefs a Lead only for a module of its phase, a Lead a Coder only for a file its module claimed for that name |
| Names follow the patterns | `phase_add` prefixes the ordinal; `module_add` refuses a non-slug; `brief_create` and `claim_file` refuse a name off the pattern |
| A phase unlocks only when its dependencies are approved | `phase_update(unlocked)`; `brief_create` and `agent_spawn` refuse a Manager of a planned phase |
| Work is accepted as incomplete only for a reported reason, after a blind review | `accept_incomplete` refuses an empty reason, a handoff without `review_compare`, and work with no open issue |
| A deferral is decided at its responsible level, and a PRD change by the user | `deferral_propose(kind)`; `agreement_decide` checks the kind's level and, for `prd`, a later `user_chat` directive |
| A dispute is decided by the closest shared ancestor of its parties | `deferral_propose(parties)` records the arbiter and owes it a wake-up; `agreement_decide` accepts only the arbiter |
| The Driver tests a build, not a server that reloads | `profile_set` refuses a build command that serves or watches; `pre_shell` limits the Driver to `build_command` and `build_command_by_path` commands |
| The Driver runs `map-test` before `map-explore` | `pre_skill` |
| A role's fallback search is recorded | `post_activity` writes a `graph_gaps` row for each `Grep` and `Glob`; the report lists them |
| A Coder re-reads its brief after a return | `pre_ledger` records the read; `handoff_submit` refuses without one since the last return |
| An agent reads only its own run's mail, in bounded batches | `message_inbox` filters by `run_id` and name and caps one call at 40,000 characters; `message_post` refuses a body over 32,000 |
| An agent that waits on a file is woken when it lands | `wait_for` records the wait; `approve` and `accept_incomplete` owe the wake-up; the watchdog reports a `wait_landed` |
| A Manager, Lead, Coder, or Driver reads its mail before it stops | The member `stop` blocks once while the caller has unread messages in its run |
| Only the owner's chain escalates an issue | `issue_escalate` |
| A finished Lead or Manager is released | `phase_update(handed_up)` refuses a live Lead; `phase_update(approved)` releases the phase; `run_finish` releases the rest |
| A non-owner requests, the owner changes | `cr_open` routing and the write gate |
| A change request closes with evidence | `cr_complete` and `cr_verify`; gates on `handoff_submit`, `approve`, `phase_update(handed_up)`, `phase_update(approved)`, `run_finish`. A release hands the released agent's open requests to its nearest live ancestor |
| A departure is signed off or reworked | `departure_decide`; gates on `approve`, `return_work`, `accept_incomplete`, `module_review`, `phase_review`, `run_finish`. `handoff_submit` closes the departures of a handoff it supersedes |
| A deferral is decided by a high enough role in its scope | `agreement_decide`; gates on `phase_update(approved)` and `run_finish` |
| A directive outcome is one of the four values | `directive_resolve` |
| The user is notified when the Driver finishes or hits an error | `drive_done`, `drive_unavailable`, and the watchdog record the notification; the Oracle's `stop` blocks until a `PushNotification` call, which `post_any` records |
| An issue that ends round 3 below the floor notifies the user now | `attempt_record` records the notification; the Oracle's `stop` blocks until the `PushNotification` call |
| The Oracle checks the repo before a Manager starts | `agent_spawn` |
| A phase hands up only after every module review | `phase_update(handed_up)` |
| A file settles only by approval, an accepted incomplete, a superseding claim, a stray release, or an agreed deferral that moves its work out | `module_review(accepted)`, `approve`'s module check, and `run_close` read `settle.py`; `file_accept_incomplete` is the Oracle's direct call |
| A child's claim outlives its parent's park or release | Only `release_file`, `approve`, `accept_incomplete`, `file_accept_incomplete`, and `run_close` close a claim. `release_file` refuses a live owner and drops a queued owner's spawn; `agent_spawn` and the queue refuse a Coder with no live claim |
| A run that cannot finish still closes on the record | `run_close` and `mcp/launch/ledger.py close` |
| A phase is approved only after the Oracle reviews it | `phase_update(approved)` |
| Code the graph maps has a test file by the end | `phase_review(accepted)` |
| A child wakes its parent after each step | The Stop hook, from the owed wake-ups |
| The Oracle keeps working while the run has work, unless a directive waits on the user | The Oracle's Stop hook |
| A background Oracle asks the user through the ledger, never through a dialog nobody sees | `pre_ask` denies `AskUserQuestion` in a background session; `user_ask` posts the question and notifies the user |
| A role never waits on a permission prompt for a write outside its claim | `pre_write` denies it before Claude Code's permission check, in every permission mode |
| The user hears about every pause, question, waiting session, and stalled run | `run_pause`, `user_ask`, `directive_resolve(needs_user)`, and the watchdog's `needs_user` and `run_stalled` reports record the notification; the watchdog logs a reminder while it waits |
| The Oracle's watchdog listener stays armed | The Oracle's Stop hook and `pre_monitor` |
