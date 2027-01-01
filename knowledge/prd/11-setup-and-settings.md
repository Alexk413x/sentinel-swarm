# Setup, launch, and settings

## Install

sentinel-swarm runs in Claude Code only: the CLI, the desktop app, or an IDE extension.
Every workflow starts `claude --bg` sessions from a local shell, the plugin's mod gates
each role session, and each host repo runs its own ledger server.
claude.ai chat ignores agents, hooks, and local servers, and Cowork runs shell commands
in a VM without the `claude` CLI, so neither surface can run a swarm. The plugin is not
uploaded to claude.ai or added to organization sync. A future launcher stays out of a
top-level `bin/` folder.

1. Add the `alexk413x` marketplace and install sentinel-swarm and codebase-kg at project
   scope in the host repo:

   ```
   claude plugin marketplace add --scope project Alexk413x/marketplace
   claude plugin install codebase-kg@alexk413x --scope project
   claude plugin install sentinel-swarm@alexk413x --scope project
   ```

   `--plugin-dir` is not enough, because the launcher does not resolve its agents. The
   `alexk413x` marketplace installs each plugin from its repository's `release` branch,
   which `.github/workflows/release.yml` builds from `main` without development files.
   The repository ships no marketplace of its own. Install cartographer and a driver
   plugin (android-driver, ios-driver, or web-driver, from the accessibility-tools
   marketplace) as well for a Driver; without them the run finishes on unit tests alone.
2. Trust the host folder once: run `claude` in it and accept the trust prompt.
   The project-scope install is what loads the plugin's mod in each role session; no
   other step installs it. `claude --bg` refuses an untrusted folder, so the mod never
   runs in a role session there. Claude Code refuses to load the plugin, mod included,
   while a `dependencies` entry (codebase-kg) is not installed for the project:
   `claude plugin list` shows "failed to load", and the role sessions run no ledger hook
   at all. The launcher and the ledger refuse that case; see "Launch" below.
3. Run setup, then the launcher.

Requirements: Claude Code 2.1.294 or later, for the mod; Python 3.9 or newer as `py`,
`python3`, or `python` on `PATH`; git; and Windows or macOS. `uv` is needed only when that
Python is older than codebase-kg's floor, for `graph_upsert`'s fallback; see
[09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).

sentinel-swarm is public under the no-resale licence in `LICENSE`: Apache 2.0 terms plus
the no-resale and prohibited-use conditions.

## Host support

The worker runtime is Claude Code. Copilot and Codex skill installation does not
load `hooks/register.tsx`, whose `claude-code` imports, event schemas, trusted
session identity, and tool names are part of enforcement. The Codex manifest
deliberately declares no role hooks. Neither packaging surface supplies a native
worker adapter.

Copilot support is additive. Its adapter and skill live in separate files.
Claude's setup, launcher, role templates, hooks, enforcement, and top-level skills
keep their behavior. The companion skill is `copilot/skills/sentinel-swarm/SKILL.md`,
not the top-level Claude skills. `copilot/README.md` explains project-local skill
installation. The companion folder is not a standalone plugin package.
`SENTINEL_SWARM_CLAUDE` selects a Claude executable; it is not a generic worker adapter.

The separate `mcp/launch/ledger.py copilot <action> [--repo <root>]` entry point
uses only the standard library. `check`, `setup`, `run`, and `resume` return exit 1
with JSON explaining unsupported native workers. They do not write host files,
check trust, run test commands, start a server, or launch workers. No Copilot-only
runtime flag changes the Claude flows.

`copilot status [--run <id>]` reads Claude records through SQLite `mode=ro` and
the panel's snapshot helpers. It never uses the panel's writable-open fallback.
It returns exit 1 with JSON `error` for a missing, unreadable, or incompatible ledger.
An empty `runs` list without an error means no matching recorded run, not completed
work. Its session liveness comes from Claude session records, not Copilot discovery.
Status starts no server or workers and grants no ledger worker identity.

The Copilot skill stops setup, run, and resume requests before changing host files
or starting processes. A user must explicitly choose a Claude-worker bridge before
another host starts Claude workers. That choice uses Claude installation,
authentication, hooks, and sessions and is not native Copilot support. The companion
does not implement a bridge or silently select one.

**Native Copilot workers (future feature).** The official Copilot SDK
documents [tool and lifecycle hooks](https://github.com/github/copilot-sdk/blob/main/docs/hooks/hooks-overview.md)
and [independent-root session management](https://github.com/github/copilot-sdk/blob/main/docs/session-management.md).
These APIs establish a candidate non-UI path, not verified Sentinel compatibility.
Session management is experimental and opt-in. Creation requires host integration;
Node.js and Rust document creation handlers, while Python's management API omits
creation until it supports host callbacks. SDK session creation is a separate API.
A native host must attach enforcement to each worker, normalize tool names and
arguments, stamp trusted identity, preserve stop/write/shell/MCP gates, and own
spawn, messaging, resume, release, permission handling, and watchdog behavior.
Hook failures must deny gated operations. An API's presence does not establish
parity with the Claude mod. Native workers versus a Claude-worker bridge is an
explicit product decision, not a setup fallback. The Claude UI port is separate.

## How the ledger runs

The ledger imports only the standard library, so it needs no venv, no `uv`, and no install
step. Every entry point runs `<python> -I -S <plugin root>/mcp/launch/ledger.py <module>
[args]`, which puts `mcp/src` on `sys.path` and runs `swarm_ledger.<module>`.

- The skills pick `py -3`, else `python3`, else `python`, and run the launcher with it.
- The hook shim and `hook.py watch` run the launcher on the base interpreter that runs the
  shim. The server starts its workers and, from `serve --detach` or the launcher, itself on
  the base interpreter (`sys._base_executable`) with `-I -S`.
- The code runs on Python 3.9: pyright checks `mcp/src` and `mcp/launch` against 3.9, and CI
  runs the launcher and the frontmatter tests on 3.9. The dev tools (`fastmcp`, `pytest`,
  `pyright`, `ruff`, PyYAML) need 3.10 and live in the `dev` dependency group.
- `swarm_ledger.frontmatter` parses the YAML subset the settings file and the role files
  use: block mappings and sequences, flow lists and mappings, quoted and plain scalars,
  and literal and folded block scalars. A test checks it against PyYAML on every shipped
  template.

## Setup

`mcp/launch/ledger.py setup [--repo <root>] [--check-trust] [--time-full-run]`, or the
`/sentinel-swarm:setup` skill, which also creates the settings file, fills in the
commands from the detected stack, confirms codebase-kg, and builds the graph. Setup:

- Writes `.claude/agents/swarm-oracle.md`, `swarm-manager.md`, `swarm-lead.md`, and
  `swarm-coder.md` from `templates/agents/<role>.md`. The templates carry no `hooks`
  frontmatter, because the plugin's mod runs the ledger hooks; see "Where the hooks
  live" in [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md). For an existing
  file setup keeps the user's frontmatter, adds any key the template has that the file
  lacks, and replaces the prompt body. It also strips any ledger command hook
  (`hook.py hook <event>`) from the file's frontmatter, keeps any hook of the user's own,
  and reports "removed the ledger command hooks the mod runs: <events>". It removes a
  `permissionMode` key, since the `permission_mode` setting decides the mode, and
  reports "removed permissionMode: <value> (set permission_mode.<role> in
  .claude/sentinel-swarm.local.md to choose a mode)". The templates carry no
  `permissionMode`.
  When the file's one-line `tools` value still lists the whole server,
  `mcp__swarm-ledger`, setup puts the template's `mcp__swarm-ledger__<tool>` names in
  its place and keeps every other tool the file lists. A `tools` value that already
  names ledger tools one by one, or a block-form list, keeps them as they are. To a
  one-line `tools` value that names ledger tools, setup adds each `mcp__sentinel-swarm__`
  tool the template lists and the file lacks, so a set-up repo gets a tool a later plugin
  version adds.
  A new file's MCP server `command` is `python` on Windows, and `python3` elsewhere
  when `python3` is on `PATH`.
- Writes `swarm-driver.md` the same way, but only when the host has
  `cartographer@cartographer` and at least one of `android-driver`, `ios-driver`, or
  `web-driver` from the `accessibility-tools` marketplace active, by the rule in
  "Plugin detection" below. Otherwise it reports the file skipped and leaves it alone.
- Adds no MCP server beyond the template's. See "MCP servers per role" in
  [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).
- Records the plugin version in `.sentinel-swarm/setup-version`. See "Setup that runs by
  itself" below.
- Before it rewrites a role file, saves the old one under `.sentinel-swarm/backup/`.
- Writes the shim to `.sentinel-swarm/hook.py`, overwriting local edits. The mod's
  fallback, `hook.py mcp`, and `hook.py watch` use it.
- Merges `{"worktree": {"bgIsolation": "none"}}` into `.claude/settings.local.json`,
  and adds `Agent(swarm-oracle)`, `Agent(swarm-manager)`, `Agent(swarm-lead)`,
  `Agent(swarm-coder)`, and `Agent(swarm-driver)` to its `permissions.deny` list, so
  an ordinary session in the host repo cannot run a role as a subagent. An exact-name
  `Agent(<name>)` rule does not block `claude --agent <name>`, so role launches still
  work. A `permissions.deny` that is not a list leaves the file unchanged.
- Sets `commit_check: false` in `.claude/codebase-kg.local.md`, adding the key to
  an existing file's frontmatter, or leaves the file alone when it already sets the
  key. See "The code graph" in
  [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).
- Adds `.sentinel-swarm/`, `.claude/agents/swarm-*.md`, `.claude/codebase-kg.local.md`,
  and `.claude/sentinel-swarm.local.md` to `.git/info/exclude`, so the settings file the
  setup skill writes stays out of `git status`.
- Reports the mode each role it wrote starts in, with where the mode comes from, as
  "swarm-<role> starts in <mode>: <source>". See "Permission mode" below.
- Prints a `test_command_by_path`, `lint_command_by_path`, or `build_command_by_path`
  suggestion for a repo with several packages that have a `test`, `lint`, or `build`
  script; see "One command per path prefix" in the settings section.
- Checks the test command, through the same runner `tests_run` uses (`cmd.exe` with
  `shell=True` on Windows, so a path that only a POSIX shell accepts fails here first):
  - With no `test_command`, it reports that the command is not set.
  - With a full command that contains `{target}` and no `full_target`, it warns that
    `tests_run(scope="full")` refuses, and stops checking.
  - For a pytest command, it dry-runs the full command with `--collect-only -q` and
    reports the collected count, or warns with the exit code and the last 15 lines of
    output: a collection error such as an import that raises `SystemExit`. Another stack
    has no dry run, and the report says so.
  - It warns that `slow_tests` has no effect when the command is not pytest.
  - With `allowed_skips` empty, it notes that any skip fails its run and so blocks every
    handoff and phase review. With `allowed_skips` set and a pytest command without `-rs`
    or `-ra`, it warns that no skip can match.
  - `--time-full-run` runs the full command once and reports its time against
    `test_timeout_s`, its counts, and whether it counts as clean. It warns when the run
    takes more than half the cap or times out, and names sharding (`pytest -n auto`, from
    pytest-xdist) or a higher `test_timeout_s` as the fix. It also warns about each skip
    `allowed_skips` does not name. Without the flag, the report names the flag.
- Proposes host commands for the `commands` setting. It reads the repo's top-level
  Markdown files, `.claude/*.md`, and `docs/` two levels deep (60 files at most), and
  finds each inline code span or line that runs a script that exists in the repo
  through `python`, `python3`, `py`, `py -3`, `node`, `bash`, `sh`, or `uv run`. It
  skips a script whose name contains `test` and one the settings already list, and
  prints one "Proposed host command" line per script, with its name, run, cwd, and
  interpreter. It writes nothing: the setup skill asks the user which to add.
- Prints the `parallelism_cap` the ledger will use, the default of 16, and that each run
  counts its own live sessions, the Oracle included. See "Parallelism" in
  [05-sessions.md](05-sessions.md).
- Reports the `notify_events` keys an existing `.claude/sentinel-swarm.local.md` lacks,
  with a block to paste: the whole block when the file has no `notify_events`, or only
  the missing lines when it has some. Each missing key uses its default until pasted.
  Setup never edits the file, so the user's values and comments stay as they are. It
  also warns about a key that names no notification type, which the ledger ignores. A
  repo with no settings file gets no line: the setup skill copies the template, which
  carries every key.
- Reports whether the repo is trusted, from `~/.claude.json` (or
  `$CLAUDE_CONFIG_DIR/.claude.json`), and prints the command that trusts it.
  `--check-trust` only checks, and exits 1 with the command when the repo is not
  trusted.

The role files take effect in the next session. A session loads agent files once, at
startup.

Setup ends its report with a line that says a fresh install needs a new session before
its tools load. A session loads plugin tools when it starts, and setup cannot run
`/reload-plugins`, so the line tells the user to start a new session, or to run
`/reload-plugins` in the current one, before `/sentinel-swarm:run`.

## Permission mode

A role session starts in the mode the user has set. The swarm picks no mode of its own.
`permissions.start_mode` decides each launch, for `agent_spawn`, `agent_resume`, the
watchdog's Oracle resume, and the launcher:

1. `permission_mode.<role>` in the settings file, when it names a mode Claude Code
   knows (`default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`,
   `manual`), is passed as `--permission-mode`.
2. Otherwise the launch passes no `--permission-mode`, and Claude Code applies the
   user's own `permissions.defaultMode`: `.claude/settings.local.json`, then
   `.claude/settings.json`, then the user's `settings.json`, with managed settings above
   all three. With none set, the session starts in Claude Code's `default` mode, where
   a background session waits for a person at each prompt.

The role file's `permissionMode` is never read; setup removes it. The swarm's limits
hold in every mode: the write, shell, `SendMessage`, and `AskUserQuestion` gates are
the mod's `tool.call` hooks, which run before Claude Code's permission check in every
mode, `bypassPermissions` included. See [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md).

## Plugin detection

The ledger counts a plugin (`codebase-kg`, a11y, cartographer, a driver plugin) as
present for a host repo by the rule Claude Code applies when it loads one. The code is
`agentfiles.plugin_installed` and `agentfiles.install_path`. A plugin is active for a repo
when both hold:

- **Enabled.** Settings files are read in this order, highest precedence first:
  `<repo>/.claude/settings.local.json`, `<repo>/.claude/settings.json`, then the user's
  `settings.json` in the config folder. The first file whose `enabledPlugins` holds a
  true or false value for the plugin id decides. A file that does not name the plugin
  leaves the lower file's value in effect, and a plugin that no file names is not enabled.
- **Installed.** `installed_plugins.json` holds an entry for the id whose `installPath` is
  a folder: a `user` entry or one whose `projectPath` is this repo. An entry recorded for
  another project counts only when the deciding settings file is the user's own, the
  repo's `settings.local.json` or the user's `settings.json`. Claude Code loads an
  enabled plugin from any install, but a repo's committed `.claude/settings.json` must
  not pull in a plugin the user installed for another project: the ledger wires that
  plugin's MCP servers into every swarm session with their tools pre-allowed.

`install_path` returns that folder. It prefers an entry for this repo (scope `local`, then
`project` with a matching `projectPath`, then `user`) and falls back to any other entry
whose folder exists, under the rule above, so the version Claude Code loads is the version
the ledger reads. The shim's `find_install` applies the same fallback rule.
The `driver_available` check is
`cartographer@cartographer` active and any driver plugin active.

Managed settings and the `--settings` flag also rank above these files in Claude Code.
The ledger does not read them. Source: Claude Code's "Find where a plugin is enabled"
in the plugin loading reference; see [13-platform-facts.md](13-platform-facts.md).

## Launch

`mcp/launch/ledger.py launch [--repo <root>] [--bg | --headless [--transcript <file>]] "<prompt>"`,
or the `/sentinel-swarm:run` skill.

- It runs setup when the shim or one of the four core role files is missing. A missing
  `swarm-driver.md` alone does not run setup.
- `--bg` and `--headless` refuse an untrusted repo and print the trust command. A
  `claude -p` session does not count as accepting the trust prompt, so a headless
  Oracle in an untrusted folder would run without the mod's hooks.
- In every mode, it runs `claude plugin list` in the repo before it starts the ledger
  server or the Oracle. It refuses to launch (exit 1) with "cannot start the Oracle: the
  sentinel-swarm plugin does not load in <repo>, so its mod would not gate the roles:
  <problem>" unless a `sentinel-swarm@<marketplace>` entry shows `Status: ✔ enabled`.
  A "failed to load" status, such as a missing dependency, or no entry is the problem
  it names (`sessions.plugin_load_problem`). The ledger adds a second guard: it refuses
  `run_start` and `brief_ack` from a session the mod never checked in for; see "The
  mod" in [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md).
- It starts the ledger server, or reuses one that answers and runs this plugin's version
  from this plugin root, then the Oracle with its agent file's model and the same flags
  as `agent_spawn`, including the ledger token header. It stops with the reason when the
  URL in `server.json` or the token fails `session_options`' checks; see
  [06-ledger-server.md](06-ledger-server.md). If the file has no `model`, it uses the
  first entry of the Oracle's approved list. When the file's model is not that first
  entry and the launch names no `--model`, it warns on stderr, naming both models, that
  the role file wins, and gives `--model <name>` for one launch or an edit to the role
  file for every launch.
- After a plugin upgrade, the server that answers still runs the older version. With no
  active run, the launch replaces it. With an active run, the launch refuses and names
  both versions: pause the run with `ledger.py pause --reason <text>`, then launch
  again. Launch runs setup only when the shim or a core role file is missing, so run
  `/sentinel-swarm:setup` after an upgrade to copy the new shim.
- Interactive by default. `--bg` starts a background session. `--headless` runs
  `claude -p` with a stream-json transcript and the prompt on stdin. Nobody answers
  questions in a headless run, so the Oracle records each assumption in the guidelines.
- It removes the variables a parent Claude Code session sets for its own children,
  such as `CLAUDE_CODE_CHILD_SESSION`, `CLAUDE_CODE_SESSION_ID`, and `CLAUDECODE`,
  from the Oracle's environment, and `agent_spawn` and `agent_resume` do the same for
  every child (`sessions.PARENT_SESSION_VARS`). A session started with them never
  registers, so `claude agents` and a send by session id miss it.
- No launch loads a channel of its own. The development-channel flag appears only when
  `CLAUDE_DEV_CHANNELS` names the user's own channels; see "Starting a child" in
  [05-sessions.md](05-sessions.md).

## Skills

| Skill | Purpose |
|---|---|
| `swarm-protocol` | Shared vocabulary, names, tool order, and rubric keys; loads when the swarm is mentioned |
| `run` | Starts a run with the launcher, when the user asks for a swarm run |
| `status` | Reads `ledger.db` read-only and prints the run's state |
| `resume` | Continues a paused, stopped, or crashed run, when the user asks |
| `setup` | Prepares a host repo |

The model can load every skill. `run` and `resume` start paid background sessions, so
their descriptions limit them to a user's request for a swarm run, and a user can also
type `/sentinel-swarm:run` or `/sentinel-swarm:resume`.

The mod registers `/swarm-pause [reason]`, `/swarm-stop [reason]`, and `/swarm-resume` in
every session of the repo, swarm sessions included, where no role's shell gate applies to
them. Each runs its `ledger.py` command with `--repo` set to the nearest folder that holds
the ledger's records, takes no model turn, and runs while a turn is in flight
(`immediate`). `/swarm-stop` leaves the session it was typed in running and says so.

### Asking an agent to halt the run

The mod registers it non-deferred, so the model sees it without a tool search.

`swarm_control({action, reason})`, with `action` `pause`, `stop`, or `resume`, runs the
same code as the three commands, so the user can ask any agent in the repo in plain
words. The role templates list it. The ledger command it runs passes no role shell gate,
so the mod refuses the tool unless:

- the call comes from the session itself, not a subagent; and
- the last prompt the session received came from the user (`composer` or `bridge`
  origin). A wake-up, a peer message, or a task notification does not count.
- In a swarm session, the first prompt of the process never counts: Claude Code stamps a
  command-line prompt `composer`, and the ledger starts and resumes agents with one.
- When the mod's `Stop` hook blocks, the turn it continues no longer counts as the user's.

## Setup that runs by itself

A user needs no manual setup after an install or an update.

- **At session start**, in a session that is not a swarm role, the mod runs `ledger.py
  setup --auto` when the repo's recorded version differs from the plugin's.
- `--auto` sets up a git repo that was set up before, or whose project or local settings
  enable the plugin. An enablement in the user's own settings alone does not count, since
  it would write files into every repo. It does nothing while a run is live.
- **At launch and resume**, the launcher and `ledger.py resume` run setup again when the
  recorded version differs. A resume goes on when setup fails and prints why.
- The session-start and resume runs write files only: they run no test command. The user
  still runs `/sentinel-swarm:setup` once to fill in the test, build, and lint commands.
- Setup never writes `.claude/sentinel-swarm.local.md`, keeps each role file's
  frontmatter, and replaces the prompt body.

## Changing settings from the panel

`ledger.py configure --repo <root>` prints the role models, efforts, and session cap as
JSON. `--role` with `--models` or `--effort`, or `--parallelism-cap <n|default|off>`, changes
them first. The panel's Settings tab runs it.

- `--parallelism-cap default` empties the line, so the cap is 16 again. The tab's `-` and
  `+` lower and raise the cap by one, and `default` goes back to 16. The JSON's
  `cap_default` is true while the line is empty.

- A change rewrites only its own lines in `.claude/sentinel-swarm.local.md`, and creates
  the file when it is missing.
- The Oracle's model also goes to the `model` line of `.claude/agents/swarm-oracle.md`,
  which wins over `models.oracle`.
- The tab picks one model for the Oracle and the Driver, and a list of approved models
  for the other roles, with at least one.
- `--effort default` leaves the role without an effort. The first effort written to a
  file also writes every other role's default, since an `effort` block replaces them all.
- A server reads the settings once, so the command stops the repo's ledger server when no
  run is live. A live run, paused included, keeps its server and its settings, and a
  change applies from the next run. A paused run picks it up only when its resume starts a
  new server.
- The Driver shows only when its role file exists.

## Settings file

`.claude/sentinel-swarm.local.md` in the host repo, YAML frontmatter. The template is
`templates/sentinel-swarm.local.md.example`. The file is not committed.

| Key | Default | Meaning |
|---|---|---|
| `runtime.<role>` | `session` | Recorded on each agent row; every role runs as a session |
| `models.<role>` | See "Models" in [01-roles.md](01-roles.md) | Approved models per role |
| `rubric.*` | See "Thresholds" in [03-scoring-and-review.md](03-scoring-and-review.md) | `target`, `floor`, `criterion_floor`, `disagreement_gap`, `plateau`, `regression_tolerance` |
| `escalation.rounds` | 3 | Escalation rounds |
| `escalation.attempts_per_round` | 3 | Non-improving attempts per round |
| `watchdog.*` | See "Watchdog" in [08-watchdog.md](08-watchdog.md) | Watchdog timing, thresholds, and server idle exit |
| `test_command` | empty | Must contain `{target}`, for example `python -m pytest -q -p no:cacheprovider {target}` |
| `test_command_by_scope.<scope>` | empty | A command for one scope (`file`, `module`, `phase`, or `full`) in place of `test_command`, for example a sharded full run, or an environment variable that only the full run needs. A scope with no entry uses `test_command`. Unknown scopes are dropped |
| `test_command_by_path.<prefix>` | empty | A map of repo-relative folder prefixes to test commands, for a repo with more than one test runner, such as `apps/web: npm --prefix apps/web test -- {target}`. Each command follows the rules of `test_command`: it holds `{target}` and no shell operator. A key is a posix path with no leading `/` or `./`, no trailing `/`, and no `..`; an entry with another key or an empty command is dropped. The longest prefix that matches a path wins. See "One command per path prefix" below. `profile_set` takes it too, and a run's snapshot keeps it |
| `test_timeout_s` | 600 | Seconds a test run's process may take. The runner kills the process tree at the cap and records the run as `timed out`. It bounds the test process, not the tool call. A value that is not a positive whole number reads as 600 |
| `full_target` | empty | What a full run puts in `{target}`, such as `tests`. A full run never runs with an empty target: when the full command contains `{target}` and this is empty, `tests_run(scope="full")` refuses, unless the call passes a target |
| `allowed_skips` | `[]` | Texts that mark a skip as an environment skip the host expects. A skip whose pytest `-rs` line (`SKIPPED [n] <path>:<line>: <reason>`), or `-v` line, contains one of them counts as clean. Every other skip fails the run |
| `slow_tests` | `[]` | pytest node ids or path prefixes that run only when a brief asks: the ledger appends `--deselect <id>` for each to a pytest command, and `tests_run(include_slow=true)` leaves them in. Another stack runs them every time |
| `build_command` | empty | Optional; the Coder's shell gate allows a command that starts with it, and the Driver's allows `build_command` only. A full test run also runs `build_command` once its tests pass, and `phase_review(accepted)` needs that build to pass |
| `build_command_by_path.<prefix>` | empty | A map of repo-relative folder prefixes to build commands, for a repo with more than one package, such as `apps/web: npm --prefix apps/web run build`. A key follows the rules of `test_command_by_path`, and a command follows the rules of `build_command`: a one-shot build, with no shell operator, and `profile_set` refuses one that serves or watches. A full test run builds with `build_command` (when set) and then with every entry, and `phase_review(accepted)` needs every build to pass. The Driver's shell gate allows every entry. See "One command per path prefix" below. `profile_set` takes it too, and a run's snapshot keeps it |
| `lint_command` | empty | Optional. Put `{target}` where the linter takes a path, for example `npx eslint {target}`, so each Coder lints only its own file. With `{target}`, the Coder's shell gate allows exactly the command with `{target}` replaced by one of the Coder's own claimed paths (its file, its test file, or a product), and every other token as written; it denies any other path and the whole app. Without `{target}`, the gate allows a command that starts with `lint_command`, as for `build_command`. The Driver's gate never allows it. Setup writes the per-file form |
| `lint_command_by_path.<prefix>` | empty | A map of repo-relative folder prefixes to lint commands, for a repo with more than one package, such as `apps/web: npm --prefix apps/web run lint`. A key follows the rules of `test_command_by_path`, and a command follows the rules of `lint_command`, including `{target}`: with `{target}`, the Coder's shell gate allows exactly the command with `{target}` replaced by one of the Coder's own claimed paths, and without it, a command that starts with the entry. The gate allows every entry to every Coder, and never to the Driver. A Coder lints a file with the entry of the longest prefix that matches it; the ledger runs no lint itself. See "One command per path prefix" below. `profile_set` takes it too, and a run's snapshot keeps it |
| `commands` | empty | Named host commands outside test, build, and lint, such as the rebuild of a derived file. Each entry has `name`, `run`, `cwd` (default `.`), and `interpreter`; an entry with no `name` or `run` is dropped. The Coder's and the Manager's shell gates allow each exactly as `cd <cwd> && <interpreter> <run>`, or `<interpreter> <run>` when `cwd` is `.`. A failing `tests_run` whose output names a command's `name` or `run` lists that command in its result's `commands`. See "pre_shell" in [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md) |
| `memory.headroom_mb` | 1500 | Megabytes of free memory the ledger keeps. `agent_spawn` queues a session whose role's estimate would take free memory below it, the watchdog starts it once memory frees, and every resume of a parked agent follows the same rule: the watchdog's, the ledger's wake-up resume, and `agent_resume`. Empty admits every spawn. See "Memory" in [05-sessions.md](05-sessions.md) |
| `memory.park_idle_parents` | `true` | Under memory pressure, the watchdog stops an idle Manager or Lead whose children still work and resumes it when a wake-up is owed to it. `false` leaves idle parents to the daemon |
| `memory.park_blocked_minutes` | 10 | While a spawn waits for memory, the watchdog stops a Coder that has sat idle on a blocker, with no heartbeat for this many minutes, and resumes it when a wake-up is owed to it. `0` turns it off. A value that is not a whole number reads as 10. See "Park blocked Coders" in [05-sessions.md](05-sessions.md) |
| `parallelism_cap` | empty | The most live sessions of one run at once, the Oracle included. Each run counts only its own sessions. Empty means 16; `0` turns it off. See "Parallelism" in [05-sessions.md](05-sessions.md) |
| `time_budget_minutes` | empty | Advisory minutes for the run. Each wake-up and watchdog line for the Oracle or a Manager ends with `elapsed <n>s / <budget>s`, or `elapsed <n>s` when empty. A value that is not a positive whole number reads as empty. See "Time signal" in [05-sessions.md](05-sessions.md) |
| `base_branch` | empty | `repo_check` tries `main`, then `master` |
| `commit_phases` | `true` | At phase approval, commit the phase's own claimed files on the run branch; never on the base branch. `false` leaves every commit to the user. See "Phase review" in [02-run-lifecycle.md](02-run-lifecycle.md) |
| `effort.<role>` | `medium` for every role | `--effort <level>` for that role's sessions. A settings file with no `effort` key gets `medium` for every role; a role left empty runs at its model's default. A brief's own `effort` overrides it |
| `prompt_cache_ttl.<role>` | `5m` for the Coder, empty for the others | `promptCacheTtl` (`"5m"` or `"1h"`) for that role's sessions |
| `pricing.<family>` | unset | `input`, `output`, `cache_read`, `cache_write_5m`, `cache_write_1h` in USD per million tokens, over the built-in price table. See "Token counting and cost" in [10-report-and-costs.md](10-report-and-costs.md) |
| `watchdog.context_windows.<family>` | unset | The context window in tokens for a model family, or `default` for every other model. See [08-watchdog.md](08-watchdog.md) |
| `role_parallelism_cap.<role>` | empty | Cap on that role's own live sessions in the run |
| `permission_mode.<role>` | empty for every role | `--permission-mode <mode>` for that role's sessions. Empty passes no flag, so the role starts in the user's own `permissions.defaultMode`; an unknown value reads as empty. See "Permission mode" above |
| `permission_hold_seconds` | 300 | How long a role session holds a call Claude Code would ask the person about, so the user can allow or deny it in the run panel. Unanswered by then, the session shows Claude Code's own prompt, answered in agent view. `0` turns holding off; a negative value reads as `0`; a value that is not a whole number reads as 300. Each hold reads the settings file again. See "Answering a permission prompt in the panel" in [17-run-panel.md](17-run-panel.md) |
| `notify` | `[push]` | The default channels for every notification type. `push`, the only channel: the Oracle owes a `PushNotification` call. `[]` or `""` turns it off; a single value reads as a one-item list; unknown values are dropped, `os` from an older file included, so `[os]` means no channel; an unset key, or `notify:` with no value, keeps `push`. See "Notifications" in [02-run-lifecycle.md](02-run-lifecycle.md) |
| `notify_events` | every type `true` except `module_approved: false` | One switch per notification type: `needs_user`, `run_stalled`, `run_paused`, `pause_reminder`, `run_resumed`, `oracle_unreachable`, `rubric_floor`, `driver`, `phase_approved`, `module_approved`, `run_finished`. `true` uses the `notify` channels, `false` sends nothing, and a channel list such as `[push]` uses only the listed channels (the ledger knows `push`; an older file's `os` is dropped, so `[os]` means no channel), whatever `notify` says. A missing key uses its default, an unknown key is dropped, and a value that is neither a boolean, a list, nor a channel name (or the retired `os`) uses the default. A type that is off, or whose list lacks `push`, owes no `PushNotification`. `ledger.py setup` reports the keys a host's file lacks with a block to paste; it never edits the file. See "Notifications" in [02-run-lifecycle.md](02-run-lifecycle.md) |
| `session_notifications` | `alerts: false`, `push: false` | Claude Code's own notifications from each session the plugin starts, apart from the ledger's notices in `notify`. `alerts` off passes `preferredNotifChannel: "notifications_disabled"` in the session's `--settings`, which silences its desktop and terminal alerts, agent view's included. `push` sets `inputNeededNotifEnabled` and `agentPushNotifEnabled`, the session's pushes to the Claude app. The Oracle's `agentPushNotifEnabled` stays on while `notify` includes `push`, since its `PushNotification` is how a `push` notice reaches the user. Claude Code documents no setting for claude.ai browser alerts from a Remote Control session, so this cannot stop those |
| `user_context` | `false` | `false` leaves the user's own context out of every session the plugin starts or resumes, the Oracle included: its `--settings` carry `autoMemoryEnabled: false` and `claudeMdExcludes` with the absolute path of the user's `CLAUDE.md` (`$CLAUDE_CONFIG_DIR/CLAUDE.md`, else `~/.claude/CLAUDE.md`). `true` passes neither, so the user's own settings apply. See "User context" in [05-sessions.md](05-sessions.md) |
| `review` | `lead` | `coder` has a fresh Coder review each handoff before the Lead decides it. Any other value reads as `lead`. See "Review by a fresh Coder" in [03-scoring-and-review.md](03-scoring-and-review.md) |
| `compact_tokens` | 150000 | The context size in tokens at which an Oracle, Manager, or Lead compacts when it ends a turn to wait on the agents below it. `0` turns it off; a negative value reads as `0`; a value that is not a whole number reads as 150000. See "Compaction while waiting" in [05-sessions.md](05-sessions.md) |
| `max_workers` | 8 | Worker processes for the ledger server's tool calls, and as many again for its hooks. `0` runs every call in the server process, one at a time. A negative value reads as `0`; a value that is not a whole number reads as 8. The server reads it at start. See [06-ledger-server.md](06-ledger-server.md) |

`-p no:cacheprovider` keeps parallel pytest runs from contending on `.pytest_cache`.

A Coder's shell gate allows only a command that starts with `test_command`, with any
`test_command_by_path` command, with `build_command`, or with any
`build_command_by_path` command, a `lint_command` or `lint_command_by_path` command as
the table above describes, read-only git, and the host commands the settings name in
`commands`; see `pre_shell` in
[07-hooks-and-enforcement.md](07-hooks-and-enforcement.md). Any other step the work
needs, such as an export, edit, and build loop over data files, goes in `commands`
under its own name, not behind `build_command`.

The gate denies any command that holds a shell operator (`;`, `&`, `|`, `<`, `>`, a
backtick, a newline, or `$(`), so a `test_command`, `test_command_by_scope` entry,
`test_command_by_path`, `lint_command_by_path`, or `build_command_by_path` entry,
`build_command`, or `lint_command` written as `cd apps/web && npm run lint` is refused
to every Coder, and `tests_run` resolves a repo-relative `{target}` from the repo root,
not from `apps/web`. Setup warns about each such template and shows the subdirectory
form, which names the directory in the command: `npx --prefix apps/web vitest run --root
apps/web {target}`, or `npm --prefix apps/web run lint`.

### One command per path prefix

A repo with several test runners, such as a web app and an API package, sets
`test_command_by_path`. A `tests_run` call picks its commands this way:

- **File scope:** the longest prefix that matches the target decides. With no match, the
  scope's usual command (`test_command_by_scope.file`, else `test_command`) runs.
- **Module, phase, and full scope:** when the target lies under one prefix, only that
  prefix's command runs. Otherwise the run collects the prefixes that hold a claimed,
  non-superseded file or test file of the module, the phase, or the run; a full run takes
  every prefix in the map. A claimed path outside every prefix also runs the scope's
  usual command. A scope that reaches no prefix runs the usual command alone, as with no map.
- **Module and phase limits:** every part whose command holds `{target}` must run only the
  scope's own tests, so a call with no target refuses when a part would run a whole folder.
  See `tests_run` in [06-ledger-server.md](06-ledger-server.md).
- **The target of each part:** the scope's usual target when it lies under the prefix,
  otherwise the prefix itself. The usual command keeps the scope's usual target, and a full
  run with no `full_target` still refuses when that command holds `{target}`.
- **One row per call:** the call still records one `test_runs` row, so the handoff and
  review gates read it as before. When more than one command applies, the runner runs the
  parts one after another, parses each part's output on its own, and sums the counts. The
  exit code is the first non-zero one. The run passes only when every part passes, and a
  failing part's reason starts with the prefix, or `default` for the usual command. The
  stored output has a `== <prefix> ==` header before each part, and the row's `command`
  joins the commands with ` ; ` in a stable order (the usual command first, then the
  prefixes in alphabetical order), so reuse and the fingerprint match keep working. The
  row's `command_parts_json` lists the parts. `test_timeout_s` applies to each part.

`lint_command_by_path` and `build_command_by_path` take the same keys and the same
longest-prefix rule. Each has its own rules:

- **Lint:** the ledger never runs a lint command; a Coder does, through its shell gate. A
  Coder lints a file with the command of the longest prefix that matches the file's path,
  and with `lint_command` when no prefix matches. The gate allows every `lint_command` and
  `lint_command_by_path` command, each under the rules of `lint_command`: a command with
  `{target}` is allowed only with `{target}` replaced by one of the Coder's own claimed
  paths, and a command without it is allowed as a prefix. The gate does not check that the
  Coder picked the longest prefix's command.
- **Build:** a build runs only in a full test run, never for the file, module, or phase
  scope. A full run builds with `build_command` when it is set, then with each
  `build_command_by_path` command in alphabetical order of its prefix, whatever files the
  run claims. A prefix never replaces `build_command`: a repo that builds only by package
  leaves `build_command` empty. Every build command runs in the repo root, after the tests
  pass and the tree check shows no change, and none has a `{target}`.
- **One row per build:** the full run still records one `test_runs` row. The runner runs
  the build parts one after another, and a failing part does not stop the next. The row's
  `build_exit_code` is the first non-zero exit code of a part (`-1` when it timed out),
  or `0`. A failing part's reason starts with its prefix, or `default` for `build_command`,
  as in `api: build failed: exit code 4`. `build_output` has a `== <prefix> ==` header
  before each part, and each part keeps an equal share of 20,000 characters.
  `build_command` joins the commands with ` ; `, in the order above, so reuse and the
  `phase_review` check that the run built with the profile's current build keep working.
  The row's `build_parts_json` lists the parts when there is more than one.
  `test_timeout_s` applies to each part. A change to `build_command` or
  `build_command_by_path` makes an earlier full run not count.
- **Entries `profile_set` refuses:** a `lint_command_by_path` or `build_command_by_path`
  entry whose key is not a repo-relative folder or whose command is empty, as for the test
  map, and a `build_command_by_path` command that serves or watches, as for
  `build_command`.

Setup never edits the settings file. For each of `test`, `lint`, and `build`, when the
repo has more than one `package.json` with that script under `apps/*` or `packages/*`, or
in the folders a root `package.json` `workspaces` field names, it prints a
`test_command_by_path`, `lint_command_by_path`, or `build_command_by_path` block to paste,
with the package manager its lockfile shows (`pnpm-lock.yaml`, `yarn.lock`, else npm).
The test block is `npm --prefix <prefix> test -- {target}`; the lint and build blocks are
`npm --prefix <prefix> run lint` and `npm --prefix <prefix> run build`, with no
`{target}`, so a Coder lints the whole package. With the setting present, it prints only
the packages the map lacks. It warns about a shell operator in a path command, as for
`test_command`.

## Plugin features

Evaluated against the plugin manifest and settings reference:

- **`userConfig`.** Built. `plugin.json` declares one option, `test_command`, prompted
  when the user enables the plugin at project scope. The `setup` skill uses
  `${user_config.test_command}` verbatim when the user set it, instead of detecting the
  stack. The prompt is a one-time install step, not something that runs in a session.
- **`experimental.monitors` (`monitors/monitors.json`).** Not built. A monitor starts
  at session start (`when: "always"`, the default) or the first time a named skill
  runs, and keeps running as a background process for the rest of that session,
  in every session that has the plugin enabled, not only a session running a swarm
  role. The watchdog listener is already scoped correctly: the Oracle arms it itself,
  per run, with `Monitor(...)`. A plugin-level monitor would instead start the listener
  in a host repo's ordinary sessions that never run a swarm.
- **`subagentStatusLine`.** Not built. It labels Claude Code's own Agent-tool subagent
  mechanism. Every role is its own Claude Code session; only the Driver carries the
  `Agent` tool, and only for cartographer's own `map-driver` and `map-reviewer`
  subagents, which belong to cartographer's own status line, not sentinel-swarm's. The
  setting would have nothing else to attach to.
- **`agent` in the plugin's `settings.json`.** Not built. It replaces a session's main
  thread with one of the plugin's own agents, for every session that has the plugin
  enabled. sentinel-swarm ships no plugin-level agents to name (the five roles are
  templates setup writes into the host repo), and forcing a role's persona onto a
  user's ordinary session in that repo would be exactly the kind of non-swarm-session
  effect the plugin must avoid.
