# The coordinator

One goal can span several repos. The `coordinate` skill makes an ordinary Claude Code
session the coordinator: it runs one swarm per repo and carries facts between them. The
coordinator is a skill, not a sixth role. It has no ledger identity, and no hook governs
it.

## Rules

- One run per repo. Each repo keeps its own ledger server, records, settings, and
  `parallelism_cap`. See "Parallelism" in [05-sessions.md](05-sessions.md).
- The Oracles never talk to each other. Every fact that crosses a repo goes through the
  coordinator, as a directive from `ledger.py directive --source skill`.
- The coordinator writes no product code. It writes each repo's PRD file and its own
  plan file, `swarm-fleet-plan.md`, in the folder its session started in. The plan file
  holds the repos, the contracts between them, the waves, each run's id and status
  token, and each fact relayed, so that a compacted session can continue.
- The coordinator starts nothing before the user confirms the number of runs.
- The user decides every held permission request. The coordinator passes the decision
  on with `ledger.py permission`.
- An Oracle reaches the coordinator only through its run's records: a `run_pause`
  reason, a question for the user, or the note on a directive the coordinator sent. The
  launch prompt tells the Oracle to pause with the exact need when the work needs a
  fact or a change from another repo.

## Where the plugin must be installed

- The coordinator's session needs the plugin loaded, for the skill and for
  `${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py`. A user-scope install covers any folder.
  A project-scope install covers only sessions started in that folder.
- Each repo needs what a single run needs; see "Install" in
  [11-setup-and-settings.md](11-setup-and-settings.md). Claude Code reads
  `.claude/settings.json` only from a session's own folder, so a plugin enabled in a
  parent folder does not load in a repo below it.
- Every `ledger.py` module takes `--repo <root>`, so the coordinator's folder does not
  have to be one of the repos.

## The status reader

`ledger.py fleet --repo <root> [--repo <root> ...]` prints one short JSON entry per
repo, read-only, for the newest run in each. It starts no server and changes nothing.

- An entry carries `repo`, `name` (the folder name), `run` (`run_id`, `state`, `ended`,
  `outcome`, `branch`, `elapsed_s`), `phases` (name and state, in order), `sessions`
  (`live`, `working`, `queued`), `paused` (the pause reason), `questions`,
  `permissions`, `findings` (`needs_user` and `run_stalled`), `directives` (id, status,
  outcome, note), and `token`.
- A repo with no ledger carries `error` and `run: null`. A repo with a ledger and no run
  carries `run: null`.
- Each text is cut at 300 characters. The entry leaves out the agent tree, briefs, and
  task lists, which `ledger.py panel` carries.
- `token` is a hash of the entry without `elapsed_s` and `sessions`, which change all
  through a live run. It moves when the run's state, a phase, a pause, a question, a
  permission request, a finding, or a directive changes.
- `--wait <seconds>` with `--since <name>=<token>` per repo returns when a repo's token
  differs from the one given, or at the timeout. It reads every `--interval` seconds, 15
  by default. A repo with no `--since` counts as changed, and a token that is already
  stale returns at once, so a change between two calls is never missed. The answer adds
  `changed`, the names of the changed repos, and `timed_out`.
- Two repos with the same folder name are refused, because `--since` names a repo by it.

The coordinator reads `panel` for one repo only to understand a problem there.

## What the coordinator does

1. Plans: one PRD per repo that stands alone, the contracts stated the same way in each
   PRD that touches them, and waves for repos that need another repo's finished code.
2. Checks every repo before it starts any: trust, `test_command`, the code graph, the
   branch, and no run that has not ended.
3. Confirms the cost with the user.
4. Launches each repo of a wave with `ledger.py launch --repo <root> --bg`.
5. Waits with `fleet --wait`, and acts on each changed repo: answers a question the plan
   answers, asks the user for the rest, relays facts with directives, resumes a run it
   unblocked, and launches the next wave when one ends.
6. Reports per repo: outcome, branch, report path, each contract, and what is open.

## Not built

- A ledger tool for an Oracle to message the coordinator. The pause reason is the
  upward channel.
- A combined view of several runs in the run panel.
