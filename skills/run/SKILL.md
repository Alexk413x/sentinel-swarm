---
name: run
description: How to start a sentinel-swarm run that takes a PRD to built, tested, reviewed code. Use for "run the swarm", "start sentinel-swarm on this PRD", "build this PRD with the swarm", or "take this PRD to done". Starts paid background sessions, so use it only when the user asks for a swarm run.
---

# run

Starts a full sentinel-swarm run: a PRD in, built and reviewed code out.

Start the run with the launcher below. Never start a `swarm-<role>` agent with the Agent
tool: the host repo denies it, and the deny rules stay.

## Before you start

1. sentinel-swarm is installed at project scope in the host repo. codebase-kg is
   installed and enabled; sentinel-swarm declares it as a required dependency.
2. `/sentinel-swarm:setup` has run in this repo. It writes the role files in
   `.claude/agents/`, the hook shim, and the settings the sessions need.
3. The host repo is trusted. A background session refuses to start in an untrusted
   folder. `setup` reports this and prints the command to fix it.
4. `.claude/sentinel-swarm.local.md` exists and its `test_command` is filled in. The
   command must contain `{target}`, for example
   `python -m pytest -q -p no:cacheprovider {target}`. Every test run in the swarm
   uses it, so a missing or wrong value blocks every handoff.
5. The host repo has a code graph at `knowledge/code_graph.db`.
6. The working tree is on the branch the run should build on, and it is up to date
   with `main`. The whole swarm works in one working tree. The ledger commits each approved
   phase's own paths, and no role commits or pushes by hand.

## Start the run

Run the launcher from the host repo root. It starts the repo's ledger server, then
starts the Oracle as a background session named `<repo>-oracle-<MMDD-HHMMSS>`:

```bash
python="$(command -v py >/dev/null 2>&1 && echo 'py -3' || { command -v python3 >/dev/null 2>&1 && echo python3; } || echo python)"
$python -I -S "${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py" launch --bg "<the PRD text>"
```

When the PRD is long, save it to a file in the repo and pass a prompt that names the
file, for example `"Build the PRD in docs/prd.md."`.

When the user names a model for the Oracle, add `--model <name>` before the prompt. It
overrides the Oracle's role file for this launch only. A model off `models.oracle`
still runs, and the launcher prints a warning: show it to the user, with its suggestion
to add the model to `models.oracle`. A model the user names for another role goes in the
prompt or the PRD in plain words, such as "use opus for the Coders"; the Oracle passes
it on.

The launcher runs setup first when a role file is missing or the plugin was updated since
setup last ran, and it refuses to start
a background or headless run in an untrusted repo. When it refuses, show the user the command it
prints and stop.

Two other modes, for a user who runs the launcher from a terminal:

- No flag: an interactive Oracle session in the terminal.
- `--headless --transcript <file>`: `claude -p`, with the stream-json transcript
  written to the file. Nobody answers questions in a headless run, so the Oracle
  makes reasonable assumptions and records each one in the run's guidelines.

## Watch the run

Every role is its own session with its own row in agent view: the Oracle in cyan,
each Manager in green, each Lead in purple, and each Coder in orange. The user can
open any row, watch it, and type into it. `claude agents` lists the same sessions.

`/sentinel-swarm:status` reads the run's state from the ledger.

## Steer a live run

An ordinary session sends the Oracle a directive with the directive command, from the
host repo root:

```bash
python="$(command -v py >/dev/null 2>&1 && echo 'py -3' || { command -v python3 >/dev/null 2>&1 && echo python3; } || echo python)"
$python -I -S "${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py" directive --source skill --sender "<your name>" "<the directive>"
```

Use `--source outside_session` when the text comes from the user outside this skill,
and `--reply-to <directive id>` to answer a question the Oracle asked. It prints the
recorded directive as JSON. A directive steers the plan, a future phase, or the
guidelines. It does not interrupt the agents; the Oracle applies it at its next safe
point.

To see whether the Oracle has read a directive, run the same command with `--status` and
no text. It prints each recent directive of the live run as JSON, with its `status`
(`unread`, `seen`, `queued`, `needs_user`, or `resolved`), the time of that state, and
the Oracle's note or outcome.

## Pause, stop, and resume a live run

To pause the run when you have to leave, without waiting for the Oracle's next safe
point, run the pause command from the host repo root:

```bash
python="$(command -v py >/dev/null 2>&1 && echo 'py -3' || { command -v python3 >/dev/null 2>&1 && echo python3; } || echo python)"
$python -I -S "${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py" pause --reason "<why>" --sender "<your name>"
```

It pauses the run as the Oracle's `run_pause` does: the run becomes `paused`, the ledger
records the pause notification, and the Oracle finds a directive that names who paused it.
Each agent finishes its current turn and starts no other one until the run resumes.
It exits 1 with the ledger's reason when no run is active or the run is already paused.
In any Claude Code session in the repo, a swarm session included, `/swarm-pause [reason]`
runs the same command with no model turn.

To take over now, stop the sessions instead. `ledger.py stop`, or `/swarm-stop`,
pauses the run, stops every session in the middle of its turn with the processes its tools
started, and prints which ones it stopped:

```bash
$python -I -S "${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py" stop --reason "<why>"
```

To continue, type `/swarm-resume`, or run the resume command:

```bash
$python -I -S "${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py" resume --sender "<your name>"
```

It sets the run back to `active`, starts the ledger server when it is not running, and
files a watchdog directive. The watchdog wakes the Oracle with it, and the Oracle arms its
Monitor again and continues. When the Oracle's session is gone, use `/sentinel-swarm:resume`
instead.

## What to expect

1. The Oracle reads the PRD, sets the project guidelines, and plans the work as a
   dependency graph of phases.
2. It starts one Manager session per unlocked phase. Each Manager starts one Lead
   session per module, and each Lead starts one Coder session per file.
3. Every file gets two reviews: the Coder's self review and the Lead's blind review.
   Passing tests and a current code graph gate every handoff.
4. The Oracle runs the full test suite at each join point and again at the end, then
   writes the final report.

Phases that do not depend on each other run at the same time, so several Coders write
different files at once. Release stops a finished session. Nothing is committed: the
user commits at the end.

## Where the records are

`.sentinel-swarm/` at the root of the working tree:

- `ledger.db` holds every brief, claim, score, review, test run, issue, and decision.
- `versions/` holds a saved copy of each file at each handoff.
- `report.md` is the Oracle's final report, written by `report_build`.
- `server.json` holds the URL of the repo's ledger server while a run is live.
- `hook.py` is the hook shim.

The folder is excluded through `.git/info/exclude`, so it never reaches the host
repo's history.
