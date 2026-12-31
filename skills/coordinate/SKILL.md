---
name: coordinate
description: How to run one goal across several repos as one sentinel-swarm run per repo, with this session as the coordinator that plans, launches, watches, and relays between the runs. Use for "coordinate the swarm across these repos", "run swarms in these plugins", "one swarm per repo for this change", or "manage several swarm runs". Starts paid background sessions in every repo named, so use it only when the user asks for swarm runs in more than one repo.
---

# coordinate

One goal, several repos, one swarm run per repo. This session is the coordinator. It
splits the goal into one PRD per repo, starts an Oracle in each repo, watches every run
with one short status call, and carries each fact one run needs from another.

For one repo, use `/sentinel-swarm:run` instead.

## What you are and are not

- You plan, launch, watch, relay, and report. You write no product code in any repo.
  The only files you write are each repo's PRD file and your plan file.
- The Oracles never talk to each other. Every fact that crosses a repo goes through
  you, as a directive.
- Never start a `swarm-<role>` agent with the Agent tool. Start runs with the launcher.
- Never answer a held permission request yourself. The user decides each one.

## What you need

- A shell tool, to run `ledger.py`, `git`, and `claude`.
- Read and write access to every repo named, to check it and to write its PRD file.
- This plugin loaded in your session. `${CLAUDE_PLUGIN_ROOT}` below is its folder. Your
  session's folder does not have to be one of the repos.
- In each repo, what `/sentinel-swarm:run` needs: sentinel-swarm and codebase-kg
  installed for that repo (project scope in the repo, or user scope), the folder
  trusted, `/sentinel-swarm:setup` done with `test_command` filled in, and a code graph
  at `knowledge/code_graph.db`. A plugin enabled only in a parent folder's `.claude/`
  does not load in a repo below it.

Every command below starts the same way:

```bash
python="$(command -v py >/dev/null 2>&1 && echo 'py -3' || { command -v python3 >/dev/null 2>&1 && echo python3; } || echo python)"
ledger="$python -I -S ${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py"
```

Every module takes `--repo <absolute repo root>`, so you never change folders.

## 1. Plan

Write the plan to `swarm-fleet-plan.md` in your session's folder. Your context can be
compacted during a long run, and this file is what you read to continue. Keep it
current. It holds:

- The goal, in the user's words.
- Each repo: its absolute root, the branch its run builds on, and the path of its PRD
  file.
- The contracts between repos: each interface, format, name, or version one repo
  provides and another uses. State each one exactly. A contract both PRDs state the
  same way lets two repos build at the same time.
- The waves. A repo that needs another repo's finished code, not only its contract,
  goes in a later wave.
- A log: each run's id and latest status token, and each fact you relayed.

Write each repo's PRD so that it stands alone: the Oracle in that repo sees nothing
else. Put the contracts that touch the repo in its PRD, word for word. Save the PRD as
a file in that repo, such as `docs/swarm-prd.md`.

## 2. Check every repo before you start any

For each repo:

```bash
$ledger setup --repo <root> --check-trust
test -f <root>/.claude/sentinel-swarm.local.md && grep -n '^test_command:' <root>/.claude/sentinel-swarm.local.md
test -f <root>/knowledge/code_graph.db
git -C <root> status --short --branch
$ledger fleet --repo <root>
```

A repo is ready when the trust check exits 0, `test_command` has a value with
`{target}`, the code graph exists, the working tree is on the branch the run should
build on, and `fleet` shows no run that has not ended. Collect every problem in every
repo, show the user the whole list once, and stop until they are fixed. Do not start
some repos while others are not ready, unless the user says so.

## 3. Confirm the cost

Tell the user how many runs you will start, in which repos, in which waves, and that
each run is a full swarm with up to 16 sessions by default (`parallelism_cap` in that
repo's settings). Wait for the user's go. Start nothing before it.

## 4. Launch a wave

For each repo in the wave:

```bash
$ledger launch --repo <root> --bg "Build the PRD in docs/swarm-prd.md. This run is one of <N> coordinated runs. A coordinator session sends you facts from the other repos as directives. When the work needs a fact or a change from another repo, do not guess and do not edit that repo: call run_pause and state exactly what you need in the reason."
```

The launcher runs setup when a role file is missing, and refuses an untrusted repo.
When it refuses, show the user the command it prints. Record each run in the plan file.

## 5. Watch with one call

Read every run with one call. It prints one short entry per repo, not the run tree:

```bash
$ledger fleet --repo <root-a> --repo <root-b> --repo <root-c>
```

Each entry has `run` (state, ended, outcome), `phases`, `sessions`, `paused`,
`questions`, `permissions`, `findings`, `directives`, and a `token`. Then wait for a
change instead of polling. Pass each repo's token back:

```bash
$ledger fleet --repo <root-a> --repo <root-b> --wait 3000 --since <name-a>=<token-a> --since <name-b>=<token-b>
```

Run the wait as a background command when your shell tool allows it, so you spend no
turn while nothing happens. With a foreground-only shell, use `--wait 540`. It returns
when a repo's entry differs from its token, or at the timeout, with `changed` naming
the repos. A repo with no `--since` counts as changed. Save the new tokens, act on the
changed repos, and wait again.

Do not read `ledger.py panel`, a transcript, or `/sentinel-swarm:status` for a repo
whose entry shows no problem. Read them only to understand one repo's problem.

## 6. Act on a change

| The entry shows | Do this |
|---|---|
| `questions` | The Oracle asks the user. Answer with `directive --reply-to <directive_id>` only when the plan file or another run's result holds the answer. Otherwise ask the user, then send the answer |
| `permissions` | Show the user the agent, tool, and summary. After the user decides: `$ledger permission --repo <root> --id <request_id> --allow` or `--deny --note "<why>"` |
| `paused` with a need from another repo | Get the fact: from the plan file, from the other run's result, or by sending the other Oracle a directive and waiting for its answer. Send it with a directive, then `$ledger resume --repo <root> --sender coordinator` |
| `paused` for another reason, or `findings` | Read that repo's `panel` once to understand it. Fix what a directive can fix. Otherwise tell the user |
| `run.ended` | Read the head of `<root>/.sentinel-swarm/report.md`. Relay each contract fact that changed to the repos that use it. When a wave is done, launch the next |
| a `directives` entry now `resolved` or `needs_user` | Read its `note`. It is the Oracle's answer to you. Relay it where it is needed |

Send a directive:

```bash
$ledger directive --repo <root> --source skill --sender coordinator "<the fact or instruction>"
```

Write each directive so that it stands alone: name the other repo, state the exact
fact, and say what to do with it. One directive carries one fact. A directive does not
interrupt agents; the Oracle applies it at its next safe point, and its state shows in
the next `fleet` entry.

To halt everything, pause or stop each repo:

```bash
$ledger pause --repo <root> --reason "<why>" --sender coordinator
$ledger stop --repo <root> --reason "<why>" --sender coordinator
```

## 7. Report

When every run has ended, tell the user, per repo: the outcome, the branch, the path of
`report.md`, each contract and whether both sides built it as stated, and what is left
open. State plainly any run that did not finish.

## Limits

- An Oracle cannot call you. It reaches you only through what `fleet` shows: a pause
  reason, a question, or the note on a directive you sent.
- Each run counts its own sessions against its own `parallelism_cap`. Free memory is
  shared: when the machine runs short, a run queues its spawns. Start fewer repos per
  wave when `sessions.queued` stays above 0.
- The records of each run stay in that repo's `.sentinel-swarm/`. Resume one run with
  `/sentinel-swarm:resume` in that repo.
