# Open items

- **Local models (on hold).** Not built: a role cannot run on a local model. Held because
  LM Studio serves other work. See [18-local-models.md](18-local-models.md).
- **Mod tests on Linux.** `hooks/register.test.ts` builds Windows-style host paths, so 15 of
  its 18 tests fail on Ubuntu and CI skips `claude plugin test .`. Make the paths
  platform-neutral, then add the command to the `validate` job in `ci.yml`.
- **Asynchronous test runs, live.** Built and unit-tested, including a real detached
  runner that records its own row. No live run has shown a full suite of 25 minutes or
  more finish under the runner while role sessions come and go, nor a recorded result
  reach an idle `--bg` session through the mod's `self_owed` poll and `$.prompt.submit`.
  Replay run A's saved ledger and run a `textstats` smoke run with a slow full command
  to confirm both.
- **macOS.** The code has POSIX branches, but no live run has happened on a Mac. Run one
  smoke test there.
- **Watchdog rescue of a dropped API call.** The idle-stall check is built to catch a
  run whose Oracle API call dropped mid-response. It has not caught one in a live run.
- **Start calls in the hook, live.** Built and unit-tested; no live run yet. A
  `textstats` smoke run should show each child's first turn reading its start calls
  from the `session_start` context, no child calling `brief_ack` itself, and each
  Coder loading `score_record` and `handoff_submit` once, before its first handoff.
- **PreCompact.** Whether `PreCompact` fires in a long session. It needs a session that
  fills its context.
- **Ledger token, live.** The token checks are built and tested against a live ledger
  process, never against a Claude Code session. A live check must force a 403 for a role
  session, confirm which key `~/.claude/mcp-needs-auth-cache.json` gets (expected
  `swarm-ledger`), and confirm that removing it and resuming the session reconnects.
  Record the result in "The ledger server" in [06-ledger-server.md](06-ledger-server.md).
- **Ledger server early exit.** Once, the server exited about a minute after it started,
  with no error in its log. It has not recurred.
- **Plugin relays in a live run.** No live run has confirmed that role sessions reach a
  plugin's shared server through the shim's stdio entry. A live run on a host with a11y
  0.8.2 or later should confirm that every role reaches the shared a11y servers through
  the a11y relay, and that no role starts a private a11y server while they answer. The
  plan is `plans/a11y-relay-smoke-test.md`.
- **Driver headers helper, live.** `http_entry` carries a driver plugin's `headersHelper` into the
  role's `--mcp-config`, and the unit tests cover the text. Only codebase-kg's helper has run in a
  `--strict-mcp-config` session. A live Driver run should confirm that the helper runs there as a
  descendant of the Claude Code process, so the server receives the owner id and a `driver_*` call
  does not return `no_owner`.
- **The Driver, live.** Built and unit-tested, never run: no host here has cartographer and a driver plugin installed yet. The first live run needs an Android app host, and must confirm the shim starts cartographer's and the driver plugins' servers.
- **Driver notifications, live.** Built and unit-tested; no test shows a real
  notification. On Windows, a dry run loaded the WinRT toast types, parsed the toast
  XML, and created the notifier, but no toast has been seen on screen. The macOS and
  Linux commands have never run. A live Driver run should confirm the toast, and that
  the Oracle's `PushNotification` call clears its Stop hook block.
- **`pre_skill`, live.** Built and unit-tested from the hooks reference and the `Skill`
  tool's input schema. No live Driver session has shown a `PreToolUse` hook firing on
  `Skill` with the skill name in `tool_input.skill`.
- **A web build that must be served.** `profile_set` refuses a build command that
  serves, and the Driver's shell runs only the build command, so nothing serves a built
  web app over HTTP. web-driver navigates to any URL the Driver passes, so a dev server
  someone left running passes every check. See "Explorations" in
  [02-run-lifecycle.md](02-run-lifecycle.md).
- **Ledger latency goal.** At 16 agents on a machine at 96% to 99% CPU, the median tool
  call takes 217 ms and the median hook 75 ms, against a goal of 150 ms, and the server
  takes 1.4 s from spawn to `server.json`, against a goal of 0.3 s. Run
  `scripts/bench/ledger_load.py` on an idle machine to judge both. See "Measured
  baselines" in [12-testing.md](12-testing.md).
- **Resume and re-key, live.** Built and unit-tested against a faked CLI. A live run must
  show a daemon-retired session resumed under a new session id and re-keyed, including
  whether its `SessionStart` hook can arrive before the ledger records the new background
  id, and that the hook-side re-key then catches it. It must also measure how long the
  `owed` hook takes when it resumes a target: up to a 15 s poll, against the mod's 10 s
  budget for the post.
- **The mod's `SendMessage` redirect, live.** The mod's `session.send` hook sends a
  model's `SendMessage` to a swarm session by session id. No real role session has shown
  it yet, including on a session that Remote Control also lists.
- **Memory-aware runs, live.** Built and unit-tested with a faked memory sampler. A live
  low-memory run must show queued spawns starting as memory frees, retired agents parked
  with the reason from `daemon.log`, parked agents resumed for their wake-ups, and idle
  parents parked on purpose. It must also confirm where a background session's pid comes
  from (`~/.claude/sessions/<pid>.json`), which the resident-memory samples need.
- **Pause hold and stop, live.** Built and unit-tested with faked sessions. A live run
  must show that a paused run's members end their turns and stay idle, that `ledger.py
  stop` ends every session and its tool processes, and that `resume` restarts the Oracle
  and the stopped members.
- **Swarm row, `swarm_control`, and panel tabs, live.** Seen in a terminal on a scratch
  repo: the row and its buttons, the panel tabs, a Settings write, setup on a first
  install and on a version change, and `swarm_control` stopping a paused run with no
  sessions. A live run must still show a halt with working sessions and the Tasks tab
  listing real task lists. The desktop app is untried.
- **Panel snapshot load.** Every session of a set-up repo reads the full `GET /panel`
  snapshot every 15 seconds while the server answers, task lists included. A query flag
  that reads task lists only for the Tasks tab would cut most of it.
- **Session-start Python process on Windows.** The row's first read and the automatic
  setup can start Python at session start. Whether that shows a console window on Windows
  is unchecked.
- **Remove the swarm code from the-index.** After a release passes the check above, the
  other plugin drops its `⌬ SWARM` segment, its status poll, and its Task List grouping.
  Until then both rows show. `swarm_status` and `open_panel` stay while a released
  the-index calls them.
- **Role sessions start 16 s slowly.** No role file lists `open_panel` or `swarm_status`,
  so each `$.tool.register` of those waits 8 s for the tool to appear before it resolves.
  Seen in `claude -p --agent` debug logs on Claude Code 2.1.347. A fix is to skip or not
  await those two in a role session.
- **Sessions the user closes by hand.** While a run is active, the watchdog and the
  wake-up paths restart a closed session, so only `pause` or `stop` halts a run. A
  proposal, not built: treat several sessions closed at once as the user taking over, and
  pause the run.
- **Report the `~/.claude.json` corruption upstream.** File a Claude Code issue with the
  2026-10-28 evidence: the parse errors from 07:49 UTC, the `.claude.json.corrupted.*`
  backups at 08:25, 08:44, and 08:55 UTC, and the file parsing again by about 14:30 UTC
  with no manual restore. See "An unreadable ~/.claude.json" in
  [05-sessions.md](05-sessions.md). The retry and the pause are built; the cause is
  Claude Code's.
- **Process-tree release, live.** Built and unit-tested with a faked process table. A
  live run must show that a background session's pid in `~/.claude/sessions/<pid>.json`
  is the process whose children are the Bash and PowerShell tools' shells, that a
  release stops a long `pytest` a Coder started, and that no shared MCP server stops.
- **Machine-wide admission, live.** Two runs on one machine must show each run's
  spawns queued against the other's starting sessions, with no low-memory retirements.
- **Re-claim churn (watch only).** In the 2026-11-14 run on 0.7.1, about 15 files were
  superseded mid-phase, mostly from command templates the shell gate denied and from a
  reboot. Both causes are fixed. Count the superseded files in the next live run. No fix
  is planned unless the churn recurs.
- **Config retry, live.** No live run has shown the retry riding out a truncated
  `~/.claude.json`, or the mod's `session.send` refusal text for one; the mod matches
  "JSON Parse error" and "`.claude.json` is corrupted".
- **A wake-up during a deliberate park.** A wake-up sent while a park is claimed stays
  owed, and `resume_parked` carries it. A wake-up sent between a session's stop and the
  next sessions listing can still be lost. The `wake_unsent` finding reports it after
  `unsent_wakeup_minutes`.
- **The npm launcher on Windows.** The ledger looks for
  `node_modules/@anthropic-ai/claude-code/bin/claude.exe` beside a `claude.cmd` shim. No
  npm install has been checked for that layout; the plain-text rewrite covers the case
  where it is absent.
- **The user's own mode, live.** A launch with no `permission_mode.<role>` passes no
  `--permission-mode`. No run has shown a `--bg` role session pick up
  `permissions.defaultMode` from `.claude/settings.local.json`.
- **Bypass on a fresh config.** A user who sets `bypassPermissions` on a machine that
  has never accepted bypass mode: no run has shown a background session accept it.
- **Closing a run, live.** `run_close`, `ledger.py close`, `file_accept_incomplete`,
  `file_delete`, product claims, and the `commands` shell rule are built and
  unit-tested against a faked CLI. No live run has used them. A live run should show
  `ledger.py close` stopping every role session and the server exiting after
  `idle_exit_minutes`, and a Coder's `git rm` and a Manager's named host command
  passing the shell gate.
- **Permission prompts answered in the run panel, live.** The mod's `tool.check` hold,
  the ledger's long poll, the panel's Allow and Deny, and the watchdog's `needs_user`
  for a held request are unit-tested against a faked ledger and engine. A live run
  should start a role session in a permission mode that prompts (`default`), have it
  call `Write` outside its allowed paths, and show the request in the panel's Waiting
  on you box and as an OS notification; Allow should let the write run and Deny refuse
  it with the panel's reason. A second request left unanswered should show Claude
  Code's own prompt in agent view once `permission_hold_seconds` pass. It should also
  confirm that the session's own `e.approver` is `person` there, and that an interrupt
  marks the request `withdrawn`.
- **Other platforms.** An exploration of running a Coder on a non-Claude CLI through
  ide-agent-tabs, not a build. The plan is `plans/other-platforms.md`.
- **The Oracle's wake of a waiting agent.** `pre_send_message` lets the Oracle wake any
  live agent of its run that is not working, because its Stop hook names such agents.
  The text of that `SendMessage` is not checked, so it can carry direction past a
  Manager.

## Proposals not built

These follow the hook failure and elicitation work of 2026-11-26. Each waits on the
condition it names.

- **Lost hooks.** `hook_unreachable` counts only hooks whose fallback reached the
  database. When the fallback fails too (no Python, a broken install), a gating event
  denies and `stuck` reports the agent later, and every other event is lost with no
  record. Proposal: the mod counts failed hooks in `$.state` and sends the count and the
  last reason with its next post that succeeds, and the watchdog compares the newest
  tool call in an agent's transcript with its `last_heartbeat_at`. Wait for live
  `hook_fallback` numbers before building either.
- **A server that stays down.** A hook's fallback restarts a dead server at most three
  times per run. The watchdog runs in the server, so nothing reports a server that is
  down after the third restart, during a paused run, or when the fallback itself cannot
  run (no Python, a broken install). Proposal: the mod's panel poll shows a server that
  does not answer `/panel` for an active run. Wait for a live run that spends the limit
  before building it.
- **Questions up the chain as ledger records.** A `decision_request`,
  `decision_answer`, `decision_wait` set modeled on the held permission requests: the
  ledger names the answerer (the asker's parent, the Oracle for a Manager, the user for
  the Oracle), refuses an answer from the asker, and answers refused on a timeout or a
  released answerer. Not built: a Coder that needs a change in another file has
  `cr_open`, and a review before a stop has the Stop hook's ledger rules. Build it when
  a question appears that the existing tools do not carry.

## Needs implementation

Each item below is marked **(needs implementation)** in its document.

- **Waiting sessions, live.** The `needs_user` finding, its transcript request text, its
  notification, and its reminders are unit-tested against a faked `claude agents --json`.
  A live run should show a role session at a permission prompt and a background Oracle at
  an `AskUserQuestion` each reported within one watchdog interval, with an OS
  notification, and reminded every `remind_minutes` until answered. It should also record
  every `waitingFor` value a live session shows in [13-platform-facts.md](13-platform-facts.md).
- **Write denies before the prompt, live.** The mod's `tool.call` gate runs before Claude
  Code's permission check by the mod API's documentation. A live Coder in
  `bypassPermissions` should be denied a `Write` under `.claude/scratch/` with the
  scratch-helper reason and no prompt in agent view.
- **`pre_ask`, live.** It reads `kind: "background"` from `claude agents --json`. A live
  background Oracle should be denied `AskUserQuestion` and call `user_ask`; an
  interactive Oracle should still be allowed the dialog.
- **A panel answer wakes the Oracle, live.** A typed answer in the run panel owes the
  Oracle a self wake-up, which its mod's 15-second poll submits. Unit-tested; no live run
  has shown an idle Oracle wake on a panel answer, the answer field take focus, a failed
  action show its error, or an agent's name open its detail card.
- **An idle Oracle's wake-up, live.** For a running, idle Oracle with no listener, the
  watchdog owes it a self wake-up, which its mod's `self_owed` poll submits. Built and
  unit-tested; no live run has shown the poll start a turn in an idle Oracle.
- **Clear-check resume, live.** `config_parses` is unit-tested. A live run should show a
  run paused on a corrupt `~/.claude.json` resume by itself within one watchdog interval
  of the file parsing again, and the Oracle continue from the watchdog directive.

## Future features

Not started and not planned for now. Claude Code support comes first; each of these
needs its own plugin support and test harness before work starts.

- **Other CLI agents as workers, starting with Copilot** ([11-setup-and-settings.md](11-setup-and-settings.md#host-support)).
  Requires a worker host, trusted identity and tool-schema adapters, fail-closed
  enforcement, session lifecycle and watchdog integration, and isolated parity tests.
  Official SDK hooks and session APIs are candidate mechanisms, not support in this
  plugin. Choose native workers versus an explicit Claude-worker bridge before
  implementing a replacement. No UI port is required for read-only ledger status.
- **The device-queue broker** ([05-sessions.md](05-sessions.md)). Needs a new plan on
  the mod's delivery path.
