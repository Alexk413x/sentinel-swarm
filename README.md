# sentinel-swarm

A Claude Code plugin that runs an agent swarm to take a PRD to built, tested, reviewed
code. An Oracle plans the run, Managers own phases, Leads own modules, and Coders write
one file each. A Driver tests the app between waves when the host has cartographer and a
driver plugin. Enforced reviews, a shared ledger, and a scoring rubric hold every role
accountable, and every hand-off requires recorded evidence, not a claim.

## Install

```sh
claude plugin marketplace add Alexk413x/marketplace
claude plugin install codebase-kg@alexk413x --scope project
claude plugin install sentinel-swarm@alexk413x --scope project
```

Run the install commands from the repo the swarm builds in. sentinel-swarm depends on
[codebase-kg](https://github.com/Alexk413x/codebase-kg), and Claude Code refuses to load
sentinel-swarm in a project where codebase-kg is not installed. Every role queries the
code graph before it plans or writes, and each Coder updates the graph for its own file.

> **Pre-1.0.** A small run works from start to finish: the hello-world smoke test passes
> with every role as its own background session, and a stopped session resumes and
> finishes its work. The hook transport runs on function hooks, an early-access Claude
> Code API that changes between releases.

## Requirements

**Copilot:** use the separate [Copilot companion](copilot/README.md) for capability
checks and read-only status. Native swarm workers are unsupported. Installing
skills or running the Python ledger does not load the Claude Code enforcement mod.
The companion never starts Claude workers as a fallback. Claude's setup, launcher,
role files, hooks, and skills remain unchanged. See the
[host support contract](knowledge/prd/11-setup-and-settings.md#host-support).

- Claude Code 2.1.294 or later: the CLI, the desktop app, or an IDE extension, on
  Windows or macOS. claude.ai chat and Cowork cannot run a swarm, because every role is a
  local background session with its own hooks.
- Python 3.9 or newer on `PATH` as `py`, `python3`, or `python`. The ledger imports only
  the standard library, so it needs no venv. On a Python older than codebase-kg's floor
  (3.10), graph writes run codebase-kg through `uv`, so install `uv` too.
- git.
- A trusted host folder: run `claude` in it once and accept the trust prompt.
  `claude --bg` refuses an untrusted folder.
- Optional: cartographer and a driver plugin (android-driver, ios-driver, or
  web-driver) for the Driver. Without them the run finishes on unit tests alone.

## Run a swarm

The plugin sets a repo up by itself after an install or an update: the next session writes
the role files and hook script, and keeps your settings. Old role files are saved under
`.sentinel-swarm/backup/`.

1. Once per repo, run `/sentinel-swarm:setup` to fill in the test command. It writes the role files to
   `.claude/agents/swarm-<role>.md`, the hook shim to `.sentinel-swarm/hook.py`, the
   settings file, and the git excludes, and it builds the code graph when there is none.
2. Run `/sentinel-swarm:run` with the PRD. It starts the repo's ledger server and the
   Oracle as a background session.
3. Watch the run in agent view: every role is its own session. `/sentinel-swarm:status`
   reads the run's state, and `/sentinel-swarm:resume` picks up a stopped run.

For one goal across several repos, `/sentinel-swarm:coordinate` runs one swarm per repo
and relays between them from one session.

To take back control, type one of these in any Claude Code session in the repo, a swarm
session included. They run at once and use no tokens:

| Command | What it does |
|---|---|
| `/swarm-pause` | Each agent finishes its current turn, then waits |
| `/swarm-stop` | Stops every session now. The run stays resumable |
| `/swarm-resume` | Continues the run |

The row above the prompt has the same controls as buttons, and its `⌬ SWARM` label
opens the run panel. You can also ask an agent to stop the swarm.

The run panel's **Settings** tab sets each role's model and effort and the number of
sessions at once. Its **Tasks** tab lists what each agent is working through.

Closing sessions by hand does not stop a run: the watchdog starts them again. Pause or
stop it first.

The run and resume skills only run when you ask for them. The swarm works in your current
working tree. The ledger commits each approved phase's own paths.

## Roles

| Role | Color | Default model | Created by |
|---|---|---|---|
| Oracle | cyan | opus | The user |
| Manager | green | opus | Oracle |
| Lead | purple | sonnet | Manager |
| Coder | orange | sonnet | Lead |
| Driver | yellow | sonnet | Oracle |

Each parent-child pair follows the same cycle: brief, work, self-review, hand up,
review, then approve, return, or accept as incomplete. Only the Coder writes project
files. A parent starts its child with the ledger tool `agent_spawn`; no role has the
`Agent` tool except the Driver, which may run only cartographer's agents.

## What it runs, reads and writes

- **Runs:** `claude --bg` sessions for every role; one ledger server per host repo, on a
  loopback port with a bearer token; the host's test, build, and lint commands; `git`; and
  codebase-kg's tools.
- **Reads:** the host repo, `.claude/sentinel-swarm.local.md`, and Claude Code's plugin
  registry, to find the installed plugins.
- **Writes:** the role files in `.claude/agents/`, the run's records in `.sentinel-swarm/`
  (the ledger database, the server's port and token, and the report), and the project
  files the Coders write. It reaches you through Claude Code's `PushNotification`, unless `notify` or
  `notify_events` turns that off; the plugin sends no OS notification of its own.

## Develop

The ledger is a Python project under `mcp/`. Run every check before you commit:

```sh
cd mcp
uv sync
uv run pytest
uv run pyright
uv run ruff check
uv run ruff format --check
cd ..
claude plugin test .
claude plugin validate --strict .claude-plugin/plugin.json
```

`scripts/smoke.sh` runs a hello-world swarm in a scratch host repo under `runs/hello/`.
`knowledge/prd/README.md` indexes the specification, one document per subject; the code
must match it. Run `sh .githooks/install.sh` once per clone.

## Licence

Free to use, including at work, and free to fork and share. You may not sell it, a fork
of it, or paid setup or hosting of it, and you may not use it for fraud or scams. See
[LICENSE](LICENSE) for the full terms.
