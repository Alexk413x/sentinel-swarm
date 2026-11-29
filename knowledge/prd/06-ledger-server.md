# The ledger server

- One server runs per host repo, over HTTP on `127.0.0.1`, with MCP at `/mcp` and a
  health check at `/health`. Every session of the run connects to it. One server per
  repo is required: its front holds the watchdog, `on_run_finish`, and the activity
  clock, and the run lock names its process.
- The ledger takes no slot in the 47821-47829 block that codebase-kg assigns to its
  plugins. Several repos run swarms at once, each with its own ledger on its own saved
  port. No session reaches the ledger through a plugin `.mcp.json`: the launcher writes
  the URL into each role's `--mcp-config`. One ledger for the whole machine would put
  every run in one failure domain and tie the watchdog and the idle exit to no single
  run.
- The server is a front process and a pool of worker processes. The front is the lean
  stdlib HTTP server in `http_front.py`. The front and the workers import only the
  standard library and run on Python 3.9 or newer; see "How the ledger runs" in
  [11-setup-and-settings.md](11-setup-and-settings.md). It checks access,
  takes the stamped `agent_id` out of each call, validates the arguments against the
  tool catalog, and sends the call to a worker. Each worker is a Python process that
  holds its own `Ledger` and SQLite connection and runs one call at a time.
- `max_workers` in `.claude/sentinel-swarm.local.md` caps the tool-call pool, default
  8. Hooks run on a second pool with the same cap, so a long tool call never holds up a
  hook. A pool starts a worker when a call finds none free,
  up to the cap, and stops one after 60 seconds idle; past the cap a call waits for the
  next free worker. `max_workers: 0` starts no workers: tool calls run in the front one
  at a time under one lock on one connection, and each hook runs in the front on its own
  connection.
- A worker runs on the base interpreter (`sys._base_executable`) with `-I -S`, with the
  package source on its path, so a Windows venv's launcher process is not started
  twice. It writes replies on a private copy of stdout
  and points its own stdin and stdout elsewhere, so a print or a child process cannot
  corrupt the protocol. A worker that exits or hangs during a call is killed; that one
  call fails with a tool error, and the next call starts a fresh worker. A call has 30
  minutes.
- What happens once per server stays in the front. A worker never shows an OS
  notification: its reply lists the notifier commands, and the front runs each one
  once. `run_finish` in a worker returns to the front, which then calls
  `on_run_finish`. Wake-ups need nothing from the front: a worker records the
  `wakeups` row and returns the `next` call in its result. The run lock
  (`lock.acquire` at `run_start`) records the front's pid, which every worker gets at
  start, so the lock lives as long as the server, not as long as one worker.
- SQLite across processes: every connection uses WAL (`DELETE` on a WSL mount that
  drvfs or 9p provides; see "Windows and WSL" below), `synchronous=NORMAL`,
  `busy_timeout` 5000, and `BEGIN IMMEDIATE` for writes (`write_tx`), so writers from
  several workers queue on the database lock instead of failing. The front migrates
  the database before any worker starts.
- No worker keeps state another worker needs. Each worker gets the settings the front
  read at start, not the file, so an edit to the file after the start reaches no
  worker. The test, build, and lint commands and their `_by_path` maps come from the
  run's settings snapshot, which `profile_set` writes: `profile_set` and `tests_run` read the snapshot first, so
  a command set in one worker reaches a test run in another.
- `graph_upsert` holds `.sentinel-swarm/kg.lock`, an exclusive file lock
  (`lock.file_lock`), while codebase-kg writes the code graph, so two workers never
  write it at once.
- `mcp/launch/ledger.py serve [--repo <root>] [--detach]` binds the port saved in
  `.sentinel-swarm/server.port`, or a free port when that one is taken, and writes
  `.sentinel-swarm/server.json` with `url`, `port`, `pid`, `started_at`, `side` (the
  server's side, `windows`, `wsl:<distro>`, or the plain platform), `version` (the
  package version), and `plugin_root` (the plugin install the server runs from). It
  logs one line with the version and the plugin root at start. A second start finds
  the first one answering and current, prints its URL, and exits 0. `--detach` starts
  the server as a background process on the base interpreter, waits until it answers,
  and prints its URL. A server counts as
  answering when `/health` returns the name `swarm-ledger` and this repo's root. It
  counts as current when `/health` also returns this plugin's version and plugin root.
  `/health` returns `name`, `repo_root`, `pid`, `version`, and `plugin_root`. The saved
  port lets a resumed session reach the ledger at the URL it started with.
- `serve.ensure_server(repo_root)` starts the server detached when it does not answer,
  waits until it answers, and returns its URL. On Windows it starts with a hidden
  console (`CREATE_NO_WINDOW`).
- Reuse rule: `ensure_server` and `serve` without `--detach` reuse an answering server
  only when it is current. A server that reports no `version` or no `plugin_root`, such
  as one from an older release, is not current. A server that is not current is
  replaced when no run is active, where a paused run or no run counts as not active
  (read from the ledger database). `ensure_server` calls `POST /shutdown` with the
  token and waits until the old server stops answering. When the old server has no
  `/shutdown` route, it terminates the pid in `server.json` through `procs.terminate`,
  after checking that the process started no later than `started_at`. It then starts the
  new server on the saved port. While a run is active, it refuses with an error that
  names both versions and both plugin roots and says to pause the run with
  `ledger.py pause --reason <text>` and launch again. `ledger.py resume` is the one
  caller that replaces a server for an active run, because the run was paused a moment
  before it. `pause`, `directive`, and the panel read the database and never call
  `ensure_server`, so a version mismatch never blocks them.
- `POST /shutdown` stops the server a moment after it answers 200. It passes the same
  `serve.refusal` checks as every route except `/health`, so it needs the token. A
  server that has no shutdown callback answers 404.
- Errors go to `.sentinel-swarm/server.log`.
- Access: every request must come from `127.0.0.1` or `::1`, carry a `Host` header of
  `127.0.0.1:<port>` or `localhost:<port>` with the server's own port, and carry no
  `Origin` header other than `http://127.0.0.1:<port>` or `http://localhost:<port>`.
  Every route except `/health` also needs `Authorization: Bearer <token>`, with the
  token from `.sentinel-swarm/http-token`. A request that fails a check gets 403 and a
  one-line reason, never 401: a 401 makes an MCP client start the OAuth flow of the MCP
  authorization spec. `serve.refusal` makes the checks, and the front runs it before
  any route.
- The token: the server creates `.sentinel-swarm/http-token` on its first start, mode
  0600, from 32 random bytes in URL-safe base64, and reuses it on every later start.
  Claude Code keeps the headers a session got at connect and sends them to a restarted
  server, so a new token per process would refuse every live session after a restart. A
  file that does not match `[A-Za-z0-9_-]{32,128}` is replaced at the next server start.
- `session_options` writes the `swarm-ledger` entry of every role's `--mcp-config` as
  `{"type": "http", "url": <url>, "headers": {"Authorization": "Bearer <token>"}}`.
  The token exists before any role starts, so no `headersHelper` and no start race
  apply. `server.json` and the token live in the host repo's working tree, so before
  either reaches a `--mcp-config`, `session_options` checks that the URL is exactly
  `http://127.0.0.1:<port>/mcp` and that the token matches `[A-Za-z0-9_-]{32,128}`. A
  failed check raises an error: `agent_spawn` refuses, and the launcher prints the
  reason and exits 1.
- `ensure_server` probes `/health`, which needs no token, and `python -m
  swarm_ledger.directive` opens the ledger database directly, so neither sends the
  token. The hook shim reads it from `http-token`.
- After a 403, Claude Code records the server in `~/.claude/mcp-needs-auth-cache.json`,
  a JSON object keyed by server name with a `timestamp` per entry, and stops connecting
  to it, in later sessions too. A live session gets a 403 only when someone deletes or
  replaces `http-token` while the run is live. To recover, stop the role sessions,
  remove the `swarm-ledger` key from that file (or delete the file when it holds nothing
  else you need), and resume the sessions. Not verified live: the key Claude Code uses
  for a `--mcp-config` server, and whether a resumed session reconnects once the key is
  gone. See [16-open-items.md](16-open-items.md).
- The ledger server runs no other MCP server. Each plugin shares its own servers
  through its own relay. See "Plugin servers" in
  [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).
- The front reads the settings file once at start, for the watchdog, `max_workers`, and
  the workers. `profile_set` changes the run's settings snapshot, not the file. The
  hooks read the file on every call, so the Coder's shell gate follows the file's
  commands.
- The watchdog runs on a thread in the front.
- MCP on `/mcp`: each request is one POST with a JSON reply; the server keeps no MCP
  session and opens no stream, so GET and DELETE get 405. A request carrying
  `MCP-Protocol-Version: 2026-07-28` gets the stateless protocol (`server/discover`,
  no `initialize`). A request with no version header, or with one of the handshake
  versions (`2024-11-05`, `2025-03-26`, `2025-06-18`, `2025-11-25`), gets the handshake
  protocol (`initialize`, `notifications/initialized`, then calls). Both answer
  `tools/list` and `tools/call` from the same catalog.
- The handshake protocol also answers `ping`, and answers `prompts/list`,
  `resources/list` and `resources/templates/list` with an empty list. The stateless
  protocol answers none of the four: each gets -32601 with HTTP 404. The 2026-07-28
  revision has no `ping`, and the server declares only the `tools` capability, so a
  client has no reason to list prompts or resources.
- The checks on a request with any other version header, in order. Each refusal is HTTP
  400 with a JSON-RPC error:
  1. `MCP-Protocol-Version`, `Mcp-Method` or `Mcp-Name` sent more than once: -32020.
  2. A version the front does not serve: -32022, with `data.supported` and
     `data.requested`. This comes before the envelope and header checks, so a client
     learns the versions to retry with whatever else its request lacks.
  3. `params._meta` missing, or without the protocol version or client capabilities
     key: -32602.
  4. The version header differs from the envelope's version, `Mcp-Method` is missing or
     differs from the body's method, or, on `tools/call`, `Mcp-Name` is missing or
     differs from `params.name`: -32020. A header value is read without its leading
     and trailing spaces and tabs, and a value in the Base64 form
     `=?base64?<value>?=` is decoded first. One that does not decode is a mismatch.
- `server/discover` lists the same versions in `supportedVersions` as the -32022 error
  lists in `data.supported`: `2026-07-28`, then the four handshake versions, newest
  first. The front serves each of them on a single POST with no session.
- `tools/list` answers `ttlMs: 0` and `cacheScope: private`. The catalog changes only
  with the plugin version, but a server of a new version replaces the old one on the
  same port, and a client that cached the list would keep the old tools.
- The tool catalog: `catalog.json` holds the `tools/list` result exactly as the fastmcp
  registrations in `server.py` list it, plus the argument schema pydantic checks where
  a tool shows a richer one (`ratings`, `applicable`, `targeted`), and the tools that
  take the stamped `agent_id`. `mcp/launch/ledger.py catalog` writes it, and a test
  fails when it differs from `server.py`. Every supported Python writes the same
  catalog, so the test passes on each of them. Arguments are checked the way pydantic's lax
  mode does: a numeric string or an integral float is an integer, an unknown argument
  is refused, a missing one takes its default. A tool result has the shape fastmcp
  gives it: the JSON as text content and as `structuredContent`, a list wrapped as
  `{"result": [...]}`, and an empty list with no content. A refusal is a tool error with
  the ledger's reason as its text.
- `server.py` keeps the fastmcp registrations. The server does not run them; they are
  the catalog's source and the in-process client the tests use, and they call the same
  front code as the lean front.
- The hook route: `POST /hook/<event>` runs the handler `mcp/launch/ledger.py hooks
  <event>` runs, on the request body, on a worker of the hook pool, and returns exactly
  the bytes that command would print. Each request opens its own `Ledger`, so it reads
  the settings file again, and closes it after the handler. The handler's stderr goes
  to the server log. Besides the access checks above, the route answers 404 for an
  unknown event and 409 unless the `X-Sentinel-Swarm-Repo` header names this server's
  repo root. A 200 answer carries the header back. See "The shim" in
  [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md).
- The panel route: `GET /panel` returns the document `mcp/launch/ledger.py panel`
  prints, as JSON, on the request's own thread. The query carries `waiting` (repeatable),
  `detail`, `brief`, and `run`, the inputs of the launcher's `--waiting`, `--detail`,
  `--brief`, and `--run`. It passes the access checks above, answers 409 unless the
  `X-Sentinel-Swarm-Repo` header names this server's repo root, and answers 200 with
  that header. The run panel reads its snapshot here while the server runs and falls
  back to the launcher otherwise; see [17-run-panel.md](17-run-panel.md).
- `permission_wait`, the run panel's long poll, runs in the front on the request's own
  thread and connection, never on a hook worker, so a session held for up to 25 seconds
  per poll does not hold up other sessions' gates. See "Answering a permission prompt
  in the panel" in [17-run-panel.md](17-run-panel.md).
- Lifetime: the launcher starts the server before the Oracle. During an active run, a
  hook's fallback starts it again when it is down, at most three times per run; see "The
  fallback restarts a ledger server that is down" in
  [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md). It exits after
  `run_finish`, and after `idle_exit_minutes` with no active run, or a paused run, and
  no session of the run running. A ledger tool call restarts the idle clock. A failed
  `claude agents --json` counts as no session running.
- The plugin declares no MCP server of its own, so an ordinary session in a host repo
  starts no ledger process and sees none of the ledger's tool names. An ordinary session
  steers a live run with `mcp/launch/ledger.py directive [--repo <root>] [--source
  skill|outside_session|user_chat] [--sender <name>] [--reply-to <id>] "<text>"`, which
  records the directive in the repo's ledger the way `directive_submit` does and prints
  it as JSON. With `--status` and no text it prints `{"directives": [...]}`: the live
  run's open user directives and its 5 newest resolved ones, each with its state (see
  "Directives" in [04-agreements.md](04-agreements.md)). It exits 1 with the ledger's
  reason when no run is active. The same session
  pauses and resumes the run without the Oracle with `mcp/launch/ledger.py pause
  --reason <text>` and `resume`; see "Pause and resume" in
  [02-run-lifecycle.md](02-run-lifecycle.md).

## Windows and WSL

- **Paths.** Windows and WSL name one repo two ways: `C:\Users\x\repo` and
  `/mnt/c/Users/x/repo`. `wsl.to_local` converts a path written by the other side into
  this side's form, and `paths.same_path` runs every stored path through it before it
  compares, so `/health`, the `X-Sentinel-Swarm-Repo` header, and the plugin root match
  across spellings. Paths under `/mnt/<drive>` compare without case under WSL. A
  worktree's `.git` file written by Windows git holds `gitdir: C:/...`; `main_git_dir`
  converts it, so a WSL session finds the main checkout's ledger and never creates one
  under the worktree. On Windows, a `gitdir: /mnt/c/...` line converts the other way.
- **One side per repo at a time.** The repo-local `.sentinel-swarm/server.json` records
  the server's `side` and `pid`, so both sides read it. A start on the other side of the
  Windows and WSL boundary refuses while that server lives: `lock.acquire` at
  `run_start`, `serve.ensure_server`, `serve.spawn_server`, `ledger.py serve`, and the
  hook fallback in `hooks/restart.py` (which refuses before it claims a restart attempt).
  The error names the side and the pid, and says to stop that run or work from that side.
  Two WSL distributions count as two sides.
- **Liveness across the boundary.** From WSL, a Windows pid is checked with
  `tasklist.exe /FI "PID eq <n>" /FO CSV /NH`. From Windows, or from another distribution, a
  WSL pid is checked with `wsl.exe -d <distro> -e kill -0 <pid>`. Each check has a
  5-second timeout. A check that cannot run (missing binary, timeout, unreadable
  output) counts the holder as live, and the error says the check failed and why. A
  holder that is not alive has its `server.json` removed, and work proceeds, as it does
  for a dead holder on the same side. A record without a `side` (a server from an
  earlier release) and any pair of sides outside Windows and WSL are never checked.
- **The machine lock.** The run lock file under `~/.claude/sentinel-swarm/locks/` stays
  per side. Its key hashes the repo's Windows spelling, so the same repo gets the same
  key on both sides when they share a config folder. On native Windows, macOS, and
  plain Linux the key is unchanged.
- **Networking.** The ledger binds `127.0.0.1` on its own side, and every session of
  the run is on that side, so NAT and mirrored networking make no difference.

## Records folder

`.sentinel-swarm/` at the root of the main checkout holds `ledger.db`, `versions/`,
`report.md` (the latest run's report), `report-<run_id>.md` for each run, `server.json`,
`server.port`, `http-token`, `server.log`, `kg.lock`, and the hook shim `hook.py`.
A worktree's `.git` file resolves to the main checkout, so every worktree shares one
ledger. The folder is excluded through `.git/info/exclude`, never the host's
`.gitignore`. One ledger holds every run in the repo. The swarm writes
the project's code in the host repo itself. Tracking is `local` only.

## Database

- Every connection opens with WAL, `synchronous=NORMAL`, foreign keys on, and a 5-second
  busy timeout. Under WSL, a database on a `9p` or `drvfs` mount (read from `/proc/mounts`)
  opens with `journal_mode=DELETE`, because those mounts do not provide the shared memory
  WAL needs. A database that a Windows session left in WAL mode switches to `DELETE` at
  the first open that finds no other connection. When another connection holds it open,
  the switch fails with a busy error, the open keeps the current mode, and the next open
  tries again. Every write runs inside `BEGIN IMMEDIATE`.
- `migrate` applies `schema.sql`, at schema version 1, when a connection opens the ledger
  for writing and the database's `PRAGMA user_version` is not the digest of the file (a
  ledger an earlier release made holds 0), then stores the digest. An open that finds the
  digest and the version row reads only: it runs no script and takes no write lock, which
  matters because every hook opens a ledger. Every statement in it is `IF NOT EXISTS`, so a ledger from an
  earlier release gains the tables and indexes added since. A column added to an existing
  table also goes in `ADDED_COLUMNS` in `db.py`: `migrate` adds each listed column the
  table lacks with `ALTER TABLE ... ADD COLUMN`. The run panel opens the ledger read-only, so it skips a
  table a ledger lacks until a server opens that ledger.
- Tables, grouped: the plan (`runs`, `phases`, `phase_deps`, `modules`, `module_deps`,
  `files`, `file_deps`, `file_moves`, `guidelines`); agents (`agents`, `agent_events`, `briefs`,
  `wakeups`); review (`handoffs`, `reviews`, `scores`, `test_runs`, `versions`,
  `attempts`, `issues`, `ideas`); agreements (`change_requests`, `departures`,
  `departure_decisions`, `deferrals`, `overrides`); communication (`messages`,
  `directives`, `watchdog_findings`, `notifications`, `permission_requests`); the Driver (`drive_requests`,
  `drive_findings`, `drive_stops`); the code graph (`graph_gaps`). Read `schema.sql`
  for the columns.
- `module_deps` and `file_deps` hold the dependencies a dependent's brief waits on,
  `file_moves` the old paths a moved claim replaces, and
  `graph_gaps` the searches the code graph did not answer. Columns that hold a gate's
  state: `briefs.contract` and `briefs.last_read_by_child_at`; `deferrals.kind`,
  `parties_json`, `arbiter_agent_id`, `open_issues_json`, `issue_ids_json`, and
  `directive_id`; `drive_requests.map_test_at`.
- Ledger enum values, such as states, outcomes, and decisions, use snake_case.
- `agent_events` is append-only, and nothing deletes rows when a run finishes.
- Each run records the plugin version and a settings snapshot.

## Tools

`mcp/src/swarm_ledger/server.py` registers every tool as a thin wrapper over a `Ledger`
method. A refused call raises a tool error with the reason. A gate never returns a
partial success.

Before any tool runs, the server checks the stamped `agent_id`, for every client:

- A swarm session still in state `registered` may call only `brief_ack` and the five
  tools that take no identity (`ledger_info`, `brief_get`, `who_owns`,
  `directive_submit`, `events`). Any other tool fails with "you are not bound to the
  ledger yet: call brief_ack(caller=...)". `pre_ledger` denies the same calls first;
  see [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md).
- A live agent may call only its role's tools (`identity.ROLE_TOOLS`).
- `run_start` and `brief_ack` fail unless a `mod_sessions` row exists for the stamped
  `agent_id` (for `run_start`, the call's `session_id`): the sentinel-swarm mod never
  checked in for a session without one, so no hook gates it
  (`identity.require_mod_session`, called from `pool.run_tool`). See "The mod" in
  [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md).

| Group | Tools |
|---|---|
| Run and plan | `run_start`, `run_status`, `run_pause`, `phase_resume`, `run_finish`, `run_close`, `profile_set`, `guidelines_set`, `guidelines_get`, `phase_add`, `phase_update`, `plan_unlocked`, `module_add` |
| Repo | `repo_check`, `repo_branch_create` |
| Briefs and agents | `brief_create`, `brief_get`, `brief_ack`, `agent_spawn`, `agent_resume`, `agent_release` |
| Ownership | `claim_file` (Lead, Manager), `file_move` (Lead), `release_file`, `who_owns`, `wait_for` (Coder, Lead), `file_delete` (Coder) |
| Messages and directives | `message_post`, `message_inbox`, `directive_submit`, `directive_inbox`, `directive_ack`, `directive_resolve`, `user_ask` |
| Tests and graph | `tests_run`, `test_run_get`, `graph_upsert` |
| Review | `score_record`, `handoff_submit`, `review_compare`, `approve`, `return_work`, `attempt_record`, `accept_incomplete`, `file_accept_incomplete` (Oracle), `version_restore`, `module_review`, `phase_review` |
| Issues | `issue_open`, `issue_list`, `issue_close`, `idea_record`, `issue_escalate` |
| Agreements | `cr_open`, `cr_accept`, `cr_complete`, `cr_verify`, `cr_list`, `departure_record`, `departure_decide`, `shortfall_record`, `deferral_propose`, `agreement_decide`, `override_grant` |
| Reporting | `status_tree`, `report_build`, `analytics_query` (one read-only SELECT, Oracle only), `events(target_agent_id, limit)`, `ledger_info` |
| Driver | `drive_request`, `drive_issue`, `drive_checkin`, `drive_done`, `drive_unavailable` |

- No tool schema lists `agent_id`. The `pre_ledger` hook stamps it through
  `updatedInput`, and Claude Code 2.1.283 and later delivers a key that the schema does
  not declare. The server's `StampedAgentId` middleware pops `agent_id` from each call's
  arguments before validation and holds it in a context variable for that one request.
  A tool reads it from there, never from its arguments.
- `caller`, `targeted`, and `finding_ids` carry parameter descriptions in the schema, and
  so do `contract`, `depends_on`, `parties`, and `directive_id`.
- Signatures that carry a gate: `module_add(phase_id, name, depends_on)`,
  `claim_file(path, test_path, for_name, depends_on, module_id, product_of)`,
  `brief_create(..., contract)`,
  `deferral_propose(body, kind, file_id, parties)`, and
  `agreement_decide(deferral_id, decision, reason, directive_id)`. `brief_get` returns
  `depends_on_contracts`, and `deferral_propose` with `parties` returns `arbiter` and
  `next`.
- `score_record`'s schema lists every rubric key, built from `rubric.DIMENSIONS`:
  `ratings` pairs each dimension with its own criteria, `applicable` requires every
  dimension key, and `targeted` lists the dimension keys. The description no longer
  repeats the key list. The ledger still validates every rating and answers with its own
  refusal message; the schema does not reject a key itself.
- Each role may call only the ledger tools that `identity.ROLE_TOOLS` names for it. Each
  role template's `tools` line lists exactly those tools as `mcp__swarm-ledger__<tool>`,
  never the whole server, and `test_plugin_surface.py` checks the sets against the
  ledger's own role checks. A role's set holds every tool that the ledger's role checks
  grant the role, and every tool that its template calls.
- The ledger also refuses a live agent's call to a tool outside its role's set, in
  `pool.run_tool`, with "the <role> role may not call <tool>". An `agent_id` that no live
  agent holds passes this check.
- `events` filters on `target_agent_id`, so the filter no longer shares the stamped
  identity's name.
- A tool that writes nothing carries the MCP annotation `readOnlyHint: true`, so Claude
  Code runs several of them from one message in parallel: `ledger_info`, `brief_get`,
  `who_owns`, `issue_list`, `cr_list`, `run_status`, `status_tree`, `guidelines_get`,
  `plan_unlocked`, `events`, `analytics_query`, and `test_run_get`. A tool that marks a row is not
  read-only: `message_inbox` marks its messages read, and `directive_inbox` sets
  `notified_at` and `seen_at`. Mark a new tool read-only only when it writes no row, file, or session.
- `tests_run(scope, target, force, include_slow)` is role-bound: `file` to the Coder
  (its own path or test path only), `module` to the Lead, `phase` to the Manager, `full`
  to the Oracle. It builds the scope's command: `test_command_by_scope.<scope>`, else the
  profile's `test_command`, with `{target}` replaced, or removed for no target. When the
  profile holds `test_command_by_path`, a call may run one command per path prefix and
  record them as one row; see "One command per path prefix" in
  [11-setup-and-settings.md](11-setup-and-settings.md). A full
  run with no target takes `full_target`; when the command holds `{target}` and
  `full_target` is empty, the call refuses, so a full run never collects from the repo
  root. A pytest command gets `--deselect <id>` for each of `slow_tests` unless
  `include_slow` is true. It parses pytest and Go output. An agent never reports a test
  result itself.
- **A test run outlives the tool call.** `tests_run` inserts the `test_runs` row in
  state `running` and starts `mcp/launch/ledger.py testrun` (`testrun.py`) on the base
  interpreter as its own detached process: a new process group with a hidden console on
  Windows (`CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`), a new session elsewhere, so
  no console window opens and no Claude Code shell or pool worker owns it. The runner
  runs the command with `shell=True` in the repo root, writes its output to
  `.sentinel-swarm/test-runs/<test_run_id>.log`, kills the process tree at
  `test_timeout_s` (default 600), parses the result, records it on the row, and deletes
  the log. The run survives the tool call, the worker that took it, and a restart of the
  ledger server.
- **A full run also builds.** When the profile's `build_command` or `build_command_by_path`
  is set, `tests_run(scope="full")` stores the build on the row (`build_command`). The
  same detached runner runs it once, in the repo root, after the tests pass and the tree
  check shows no change, under the same `test_timeout_s`. With `build_command_by_path`,
  the runner builds with `build_command` (when set) and then with each entry in
  alphabetical order of its prefix, runs every part even when one fails, and records one
  row: `build_command` joins the commands with ` ; `, `build_parts_json` lists them, the
  output has a `== <prefix> ==` header per part, and `build_exit_code` is the first
  non-zero exit code of a part. See "One command per path prefix" in
  [11-setup-and-settings.md](11-setup-and-settings.md). A build never runs for another scope, after failing tests, or on the
  request thread: the runner records `build_exit_code` (`-1` when it timed out),
  `build_output` (the last 20,000 characters), and `build_duration_ms` on the same row.
  A build that fails or times out sets the row's `reason` (`build failed: exit code N` or
  `build timed out`) and the run is not clean. `tests_run` returns a `build` object with
  `command`, `state` (`passed`, `failed`, `timed out`, `running`, or `not run`),
  `exit_code`, and, for a failed build, the last 2,000 characters of its output. A row
  with a build may run for twice `test_timeout_s` plus 120 seconds before the sweep marks
  it `abandoned`; each test command part and each build command part adds one more
  `test_timeout_s`. A reused run copies the build columns, so a reused run never builds
  again, and a run reuses only an earlier run with the same `build_command` text. With no
  `build_command` and no `build_command_by_path`, a full run is unchanged.
- `tests_run` waits up to 20 seconds for the run to end. A run that ends in time comes
  back as its result. A longer one returns `state: "running"` with its `test_run_id`
  and a `next` that says to end the turn. When the runner records the result, it owes
  the caller a wake-up from itself (`from_agent_id` = `to_agent_id`, reason
  `test_run`) whose pointer names the run, its outcome, and `test_run_get`. See "Test
  results" in [05-sessions.md](05-sessions.md). A call that finds its own run of the
  same command on the same tree still running waits on that run instead of starting
  another.
- A row's `state` is `running`, `done`, `stale`, or `abandoned`. A full run compares the
  working tree's fingerprint at its end with the one at its start; when they differ it
  records `stale`, with the reason, and the run counts for nothing. Other scopes keep the
  start fingerprint only. A row whose runner process is gone without a result, or that
  runs past `test_timeout_s` plus 120 seconds, or that has no runner pid 60 seconds after
  it started, becomes `abandoned`, and the caller is owed the wake-up. The server sweeps
  for these at start and on each watchdog pass, and `tests_run` sweeps before it starts
  a run, so a server restart never leaves a row `running` with nothing behind it.
- A run counts as clean when its state is `done`, its exit code is 0, nothing failed,
  at least one test passed, nothing errored, and every skip matched `allowed_skips`
  (`allowed_skipped` = `skipped`), and, when the row carries a `build_command`, its build
  exited 0. The counts come from the runner's last summary line
  (pytest, vitest, jest), so a logged line such as "1 failed attempt" cannot fail a green
  run; output with no recognised summary line is scanned as a whole, and `go test` is
  counted by its `ok`, `FAIL`, and `--- SKIP` lines. The after-run checklist applies the
  same rule to the last full run. `handoff_submit`, `cr_complete`, `module_review`, and
  `phase_review` read clean runs only.
- `tests_run` stores the last 20,000 characters of output in the ledger, and returns a
  summary of at most 4,000: the last 500 characters of a pass, or the first traceback
  from the `FAILURES` section and the `short test summary info` section of a failure.
  Output in another format returns its last 4,000 characters. `output_chars` gives the
  stored length, and `test_run_get(test_run_id)` returns the run, with its state and
  full output once recorded, and `ok`, to any agent of the run. A large suite fits the
  cap by sharding: `pytest -n auto` from pytest-xdist, set in
  `test_command_by_scope.full`.
- `tests_run` reuses a passing run instead of running again when an earlier run of the
  same run used the same command on the same working tree: the same `HEAD`, the same
  tracked changes (`git status --untracked-files=no`), and the same contents of every
  file and test file claimed in the run. Only a `done` run is reused. It records a new row that copies the earlier
  result, with `reused_from` naming it and `duration_ms` 0, and returns `reused: true`.
  Every gate then reads the new row as it reads any run. `force=true` always runs. Any
  edit, shell change, or hand-up that changed a claimed or tracked file changes the
  fingerprint, so a stale pass is never reused. A host outside git never reuses.
- `run_status` and `status_tree` return a run summary (`run_id`, `state`, `outcome`,
  `branch`, `plugin_version`, `started_at`, and the decoded `repo_check`), not the run
  row. The PRD text comes back only with `include_prd=true`, and the settings snapshot
  never does. Their agent lists carry names, not session ids (`parent` is the parent's
  name), and leave out empty fields; a file's `owner` is the owner's name. A `parked`
  agent carries its `park_reason` and `session: "closed"`: it is live in the ledger,
  but its session is closed. `run_status` also lists the open `file_waits`.
  `agent_spawn` leaves empty fields and the settings snapshot out of its result.
- `version_restore(version_id)` restores a saved version onto the Coder's own file: a
  test file's version onto its `test_path`, any other onto its `path`. It marks the file
  stale, as an edit does. A deletion version deletes the file.
- `mcp/launch/ledger.py close [--repo <root>] [--file ID=REASON ...] <outcome>` runs
  `run_close` from a terminal, outside any session, for the run's owner. See "Settling
  a file and closing a run by the Oracle" in [02-run-lifecycle.md](02-run-lifecycle.md).
- The server itself shows a desktop notification for each notification it records, of
  any type in "Notifications" in [02-run-lifecycle.md](02-run-lifecycle.md). It runs
  from `notify.py`, in a background thread, when the notice's channels include `os`.
  A failure goes to the server log.
  See "Notifications" in [02-run-lifecycle.md](02-run-lifecycle.md).
