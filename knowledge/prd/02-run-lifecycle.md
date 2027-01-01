# The run lifecycle

## Start

The launcher starts the ledger server, then the Oracle session with the PRD as its first
message. The Oracle then calls, in order:

1. `ToolSearch(query="select:<the role's working set>")`. This call waits for a ledger
   server that is still connecting. Every role makes it first, with one `select:` that
   names the ledger tools, the `kg_search` tool, and the deferred built-in tools its
   template uses most, so the role spends one model turn loading tools instead of
   one per tool. The list lives in each role template's start. Every other role's
   start calls (`brief_ack`, `ledger_info`, `brief_get`, `guidelines_get`, and
   `run_status`) run in its `session_start` hook, so its list leaves them out. See
   "Start calls" in [05-sessions.md](05-sessions.md).
2. `ledger_info()`.
3. `run_start(prd, session_id)`. It opens the run and registers the Oracle.
4. `repo_check(fetch)`, then `repo_branch_create(name)` or a question to the user. See
   "Git in the host repo".
5. `profile_set(test_command, build_command, lint_command, test_command_by_path,
   lint_command_by_path, build_command_by_path)`. Each `_by_path` argument replaces
   the run's whole map of path prefixes to that kind of command, and `{}` clears it; the
   call refuses an entry whose key is not a repo-relative folder or whose command is
   empty. It refuses a build command, or a `build_command_by_path` entry,
   that serves or watches, because the Driver tests one build made at the start of an
   exploration: one whose words include `--watch`, `serve`, or `dev-server`, or a
   `dev` or `start` script run through `npm`, `yarn`, or `pnpm` (`npm run dev`,
   `npm start`, `yarn dev`, `pnpm dev`). `npm run build` and `gradlew assembleDebug`
   pass. The word list lives in one place, `ledger.py`.
6. `guidelines_set(body)`: the architecture, stack, conventions, commands, and every
   assumption about the PRD. Lower layers read it with `guidelines_get`.
7. `phase_add(name, depends_on, goal)` once per phase, in dependency order. The stored
   name is `p<ordinal>-<name>`; see "Names" in [01-roles.md](01-roles.md). `depends_on`
   names phases of this run; `phase_add` refuses an id from another run. `goal`, one or
   two sentences on what the phase delivers, is optional; the ledger keeps it in
   `phase_goals`, and the run panel shows it as the phase's brief until the Oracle
   briefs the phase's Manager.
8. `phase_update(phase_id, "unlocked")` for each phase with no dependency.
9. Arm the watchdog listener. See "Watchdog" in [08-watchdog.md](08-watchdog.md).

## Phases, dependencies, and waves

- A phase is one chunk of work with one Manager. The plan is a dependency graph of
  phases, not a fixed list. A phase unlocks when every phase it depends on is approved.
- A wave is the set of phases whose dependencies are all approved, so they run at the
  same time. `plan_unlocked()` lists the phases that are not approved and whose
  dependencies are all approved.
- Phase states: `planned`, `unlocked`, `working`, `handed_up`, `approved`. A Manager
  sets only its own phase, and only to `working` or `handed_up`. The Oracle sets every
  other state.
- `phase_update` makes only these moves: `planned` to `unlocked` (every phase it
  depends on approved), `unlocked` to `working`, `working` to `handed_up`, `handed_up`
  to `approved`, `handed_up` to `working` (rework), and the Oracle's `unlocked` to
  `planned`, which re-locks a phase nobody has started. The Manager's
  first `module_add` sets an `unlocked` phase to `working`, so no template step does. A phase has started when any
  agent of it (live or ended), any module, or any brief names it; the re-lock refuses
  then. `approved` is final. The phase must belong to the caller's run. A refused move,
  including setting the state a phase already has, names the current state and the legal
  next states. The ledger's own writers do not pass through this table: a returned
  `phase_review`, and a change-request fix wave, reopen a `handed_up` phase to
  `working` directly. A hand-up resets `handed_up_at`, so an accepted `phase_review`
  from before a rework never satisfies a later approval.
- A run has a typical shape. **Foundation:** setup and shared helpers first, because
  other work waits on them. **Scale out:** the approved foundation unlocks parallel
  phases. **Scale down:** integration phases bring the parts together with fewer
  agents.
- `phase_update(phase_id, "unlocked")` refuses while a phase it depends on is not
  `approved`, and names it. `brief_create` and `agent_spawn` refuse a Manager whose
  phase is still `planned`.
- A join point is where parallel phases feed a later phase. It needs no gate of its
  own: each feeding phase's `phase_review(accepted)` needs a passing full run after its
  own hand-up, and the join point unlocks only once every feeding phase is approved. So
  the newest full run comes after every feeding hand-up when the join point unlocks.
- The plan changes during the run. Higher layers add work from validated findings, or
  schedule it for a later phase.
- The same ordering applies inside a phase and a module: helpers come before the files
  that use them. `module_add(phase_id, name, depends_on)` records the modules of the
  same phase a module uses, in `module_deps`, and refuses an id outside the caller's
  phase. `claim_file(path, test_path, for_name, depends_on)` records the files of the
  same module a file uses, in `file_deps`, and refuses an id that is not a claimed
  file of the caller's module. It also refuses a `depends_on` that names an earlier claim
  of the same path, or that reaches an unsettled dependent of that path, since the
  replacement would depend on itself. A superseded claim's dependencies do not count.
- Contracts come before implementations. `brief_create(..., contract)` records the
  public contract of the child's file or module. A Coder or Lead brief whose file or
  module has dependencies is refused until each dependency's latest brief has a
  non-empty `contract`, and the refusal names the missing ones: a dependent is briefed
  only after its helper's contract is on record. `brief_get` returns
  `depends_on_contracts`, each dependency's id, name, and contract, so the dependent
  reads the contract from the record. The dependent Coders test against it with test
  doubles instead of waiting. "Blocked" means the contract is missing or wrong.
- A Coder whose tests cannot run until another file exists calls
  `wait_for(path, reason)`, and a Lead calls it for a file of another module. The ledger
  records an open row in `file_waits`, keyed by the waiter and the path. It refuses an
  empty reason, a path no module plans, the Coder's own file, a Lead's own module's
  file, and any role but a Coder or Lead. Calling it again for the same path keeps one
  wait and takes the new reason. When the file's latest claim is already `approved` or
  `incomplete`, the call returns `waiting: false` and records nothing. Otherwise
  `approve`, or `accept_incomplete`, of that path closes every open wait on it and owes
  each live waiter a wake-up from the approving Lead, with the file named in the
  pointer. The result lists them as `woken_waiters`, each with its `next`. Releasing a
  waiter closes its waits. `run_status` lists the open waits of live agents as
  `file_waits` (waiter, role, path, reason, the file's state). An agent with an open
  wait is not told to hand off when its Stop hook fires. The watchdog reports a wait
  whose file is already settled: see `wait_landed` in [08-watchdog.md](08-watchdog.md).
- Whether the Lead or Manager declared every real dependency, and whether a contract is
  right, stays their judgment. A missing `depends_on` lets a dependent start without a
  contract; the Lead review and `review_compare` judge the result.

## Modules

- A Manager adds modules to its own phase with `module_add`. A module name is a slug.
- Module states: `planned`, `returned` (by `module_review` or a departure pushback), and
  `approved`. `approve` sets it when no file of the module is still pending,
  `module_review(accepted)` sets it, and `phase_update(approved)` sets it on every module
  of the phase not yet approved. `migrate` also sets a `returned` module of an approved
  phase to `approved`, which repairs ledgers made before these rules.

## Briefs

- `brief_create(child_name, child_role, model, body, phase_id, module_id, file_id,
  contract)` refuses a caller whose role is not the child role's parent, a model outside
  the child's approved list, a name a live agent holds, a second unacknowledged brief
  for one name in the same run (a brief an earlier run left behind does not count), and a
  name off the pattern in "Names" in [01-roles.md](01-roles.md).
- It also checks the scope ids against the caller. An Oracle's Manager brief needs a
  `phase_id` of the run whose phase is not `planned`. A Manager's Lead brief needs a
  `module_id` of the Manager's own phase. A Lead's Coder brief needs a `file_id` of the
  Lead's own module whose live claim names `child_name`.
- A brief's body holds the whole task: the goal, the scope, what the tests must prove,
  the contracts, and the guidelines that apply.
- `brief_get(caller_name, child_name)` needs no identity, so a child reads its brief
  before it is bound. The `pre_ledger` hook sees each call: when the calling session is
  the brief's child, it records `briefs.last_read_by_child_at`. The `session_start`
  hook records the same read when it hands the child its brief.
- `brief_ack(caller)` binds the child's name to its session. The child's
  `session_start` hook calls it. Nothing else in the ledger works for the child before
  it: `pre_ledger` denies the other tools. See "Identity" and "Start calls" in
  [05-sessions.md](05-sessions.md).

## Files and claims

- A Lead claims each file with `claim_file(path, test_path, for_name)` before it writes
  the Coder's brief. The claim is the file lock.
- Every path a claim or a move names (`path`, `test_path`, `moved_from`, and
  `file_move`'s new paths) is a file's path from the repo root, with `/` separators.
  The ledger refuses an absolute path, a drive letter, a leading `:`, a `..` part, a path
  that resolves outside the repo, and a path under `.git`, `.claude`, or
  `.sentinel-swarm`, since a claim grants its Coder write and delete rights on it.
  `file_delete` also refuses a target that resolves outside the repo.
- A Manager may claim a path no module owns into one of its own modules with
  `claim_file(path, test_path, for_name, module_id=<the module>)`. `for_name` is a new
  Coder name of that module, and the module's Lead briefs the Coder. A Lead's claim
  stays in its own module.
- One Coder owns one file. The ledger refuses a second live claim on a path, and a
  second live claim for one Coder name.
- A generated file, such as a build output, is claimed as a product of the file it is
  built from: `claim_file(path, None, for_name=<the source's Coder>,
  product_of=<source file_id>)`. A product has no test path and no Coder of its own.
  The source's Coder writes it, and the write gate allows it. The source's handoff saves
  its version, and the product takes the source's state through the handoff, the
  approval, a return, and an accepted incomplete. A write to the product marks the
  source stale.
- `test_path` is optional for a file with no code, such as a README, a config file, or
  an empty package marker. Its handoff runs no tests, and the reviews judge it. The
  ledger reads the strings `""`, `"none"`, and `"null"` as no test file. The Oracle's
  `phase_review` refuses any such file that the code graph maps with a function or
  class, with two exceptions: a file whose path no longer exists, and a file claimed with
  `no_test_reason`.
- `claim_file(..., no_test_reason=<why>)` is for a file with code and no behaviour to
  test, such as types, constants, or fixtures. The ledger stores the reason on the claim.
  It refuses a reason together with a `test_path`, and an empty or whitespace reason.
  `status_tree` and the run report show each file's reason, so the Oracle can judge it.
- A standalone test file is claimed with `test_path` equal to its own path. The refusal
  from `phase_review` names this and `no_test_reason` as the two ways out.
- A re-claim of a released path in the same run supersedes the old claim. The old row
  becomes `superseded`, and every gate treats it as settled. The re-claim also carries
  the old claim's links to the new file: an unacknowledged Coder brief for the new
  claim's Coder name moves to the new `file_id`, and each dependent file that is not
  settled now depends on the new file instead of the old one. A settled dependent keeps
  its row as history. A change request moves too; see [04-agreements.md](04-agreements.md).
- **A move is one claim with both paths.** `file_move(path, new_path, test_path=None)`
  points a live claim of the Lead's module at a new path, and at a new test path when
  given; the claim keeps its Coder, its `file_id`, and its dependencies. It refuses a
  handed-up file, a path with no live claim, and a new path any live claim holds. The old
  file and old test file go in `file_moves`, one row per path. For a move planned before
  the Coder starts, `claim_file(..., moved_from=[<old path>, <old test path>])` records
  the same rows, and refuses an old path a live claim holds. A product has no
  `moved_from`. The paths in `file_moves` change what the claim's Coder may do, and only
  that: it deletes them with `file_delete` or `git rm` (neither writes them), and
  `graph_upsert` accepts a node that re-anchors from them to the Coder's new paths (see
  "The code graph" in [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md)).
  `tests_run` and the write gate follow the claim's new paths. A test run's fingerprint
  includes every path in `file_moves`, so deleting the old file invalidates a reused run.
  The result's `next` tells the Lead to post the new paths to the Coder.
- `release_file(path)` drops a claim that is no longer needed, with its products. It
  refuses while the owning Coder is live: release the Coder first with
  `agent_release`. When the owner is a queued spawn, it drops that spawn, so a Coder
  never starts on a released claim. Only the Lead of the file's module may release it.
  `who_owns(path)` names the live owner.
- `agent_release(<child name>)` on a queued child cancels its spawn and keeps its brief
  and its claim.
- `agent_release(<child name>)` on a child with no agent and no queued spawn voids the
  child's unacknowledged brief, when the caller wrote it. The brief gets `voided_at`, and
  every unacknowledged-brief check ignores it: `brief_create` accepts a new brief for the
  name, `agent_spawn` and `brief_ack` find none, and `brief_get`, the contract check
  for a dependent, the panel, and the fix list skip it. A voided Coder brief leaves the
  file claim alone.
- `agent_spawn`, and the queue when memory frees, refuse a Coder whose file has no live
  claim for it; the queue drops the spawn and tells the parent why.
- Nothing else ends a claim early. Parking a parent under memory pressure, releasing
  it, or replacing it keeps every claim of its queued and live children.
- File states: `claimed`, `handed_up`, `returned`, `approved`, `incomplete`,
  `released`, `superseded`.
- A file is settled when it is `approved`, `incomplete`, or `superseded`; when it is
  `released` and its path does not exist; or when a deferral of kind `phase`, `plan`,
  or `prd` on it is agreed, which moves its remaining work out of the plan. A `file` or
  `module` deferral does not settle a file: it trims the task while the Coder works.
  `module_review(accepted)` sets a stray released claim to `superseded` and a deferred
  file to `incomplete`, and releases it.

## Handoff

`handoff_submit(file_id, open_issues, departures)` is the Coder's hard check. It
refuses unless:

1. The caller owns the file.
2. No change request on the file that a Coder accepted is still uncompleted.
3. When the file has a `test_path`, the ledger runs `tests_run(scope="file")` on it
   and the run is clean: exit code 0, at least one test passed, zero failed or errored,
   and every skip named by `allowed_skips`. A run still going after the 20-second wait
   refuses the handoff with its `test_run_id`; the Coder ends its turn, and once the
   wake-up names the result, `handoff_submit` reuses that run on the unchanged tree.
   A file run's tree is `HEAD` plus the content of the file, its test file, its
   products, and the files it depends on (`file_deps`), not the rest of the tree, since
   other Coders edit the run's other files the whole time; module, phase, and full runs
   fingerprint `HEAD`, `git status` of every tracked change, and every file claimed in
   the run. A file run recorded before this rule never matches again, so the first
   handoff after an upgrade runs its tests once more.
   A deleted file whose test file is deleted too runs no tests.
4. The code graph is current for the file, and neither the file nor its test file is stale against its recorded baseline. See "The code graph" in [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).
   A binary file is read as bytes: its anchors need no symbol check. A deleted file
   needs the opposite: no node may still anchor on it, and `handoff_submit` removes
   those anchors itself (see "Deleting a file" below). A claim that replaces files
   (`file_moves`) also needs each replaced file gone from disk and no node anchored on it.
5. A self review exists and is newer than the Coder's last edit of either path.
6. After a returned handoff of the file, the Coder has read its brief with `brief_get`
   since the latest return. This is principle 9 in [01-roles.md](01-roles.md).

On success it saves a version of the file, the test file, and each product in
`.sentinel-swarm/versions/`, hashing the bytes as they are, so a binary file hands off
like any other. A path that no longer exists is saved as a deletion version
(`versions.deleted` 1, empty content, no stored copy). It records the handoff as
`submitted`, writes each string in
`departures` as a departure row, sets the file and the Coder to `handed_up`, and owes
the Lead a wake-up. It also sets every earlier `submitted` handoff of the file to
`superseded` and closes their open departures; see "Departures" in
[04-agreements.md](04-agreements.md). `review_compare`, `approve`, `return_work`, and
`accept_incomplete` refuse a superseded handoff, and the watchdog and the Oracle's Stop
hook do not count it as work awaiting review.

With `review: coder`, a reviewing Coder passes `review` to `handoff_submit`, and the Lead's
steps differ for a file the review did not change. See "Review by a fresh Coder" in
[03-scoring-and-review.md](03-scoring-and-review.md).

**Deleting a file.** A Coder deletes its own file, test file, product, or a file its
claim replaces with `file_delete(path)`, or with `git rm <path>` through its shell gate.
Either marks the file stale. The shell gate denies every other delete command
(`Remove-Item`, `rm`, `del`, `erase`, `rmdir`), and its denial names `file_delete(path)`
and the paths the Coder owns. The Coder then scores and hands off as for an edit, and the
Lead reviews the deletion. Restoring a deletion version with `version_restore` deletes
the file again.

Before `handoff_submit` checks the graph, it removes the anchors on each of the claim's
own paths (file, test file, products) that no longer exist on disk. A node left with no
anchor is deleted, with its outbound edges and the edges that point at it. A node that
anchors other files keeps those anchors, and keeps its baselines, because the write does
not re-baseline. The handoff result lists the node ids as `graph_pruned`
(`deleted_nodes`, `reanchored_nodes`). The Coder needs no `graph_upsert` for a deletion,
and no Coder has a node-delete tool. `file_accept_incomplete` removes the anchors of a
deleted file the same way and lists the node ids as `graph_pruned`.

## Lead review

The Lead reads `handoff_diff(handoff_id)`: the change to the file and its test since
the handoff before it, else since `HEAD`, capped at 20,000 characters, with the recorded
test run. It opens a file only when the diff cannot settle a rating, and reruns no test.
The ledger enforces this order:

1. `score_record(kind="lead")` for the file. It is refused once `review_compare` has
   run for the handoff, so the Lead scores blind.
2. `review_compare(handoff_id)` returns both score sets and the dimensions that
   disagree.
3. `departure_decide` for each departure the handoff carries.
4. One decision. `approve`, `return_work`, and `accept_incomplete` act on a
   `submitted` handoff only, and refuse a `returned`, `approved`, `incomplete`, or
   `superseded` one, naming its state; after a return the Lead waits for the Coder's new
   handoff. `review_compare` is not a decision and still runs on any handoff that is not
   superseded.
   - `approve(handoff_id)` refuses without a comparison, when the Lead review since the
     handoff fails the pass rule, while the file has an open issue, while a change
     request on the file is not verified or declined, and while a departure on the
     handoff is `open` or `pushed_back`. It also refuses a handoff that a regression
     discarded, a handoff whose file or test file changed after the handoff was
     submitted. Once the file has two Lead reviews and a fix attempt, it also refuses a
     handoff that `attempt_record` has not classified. It approves the handoff, approves
     and releases
     the file, marks pushed-back departures of the file `reworked`, releases the Coder
     and stops its session, and approves the module when no file of it is pending.
     A file that fails the pass rule still approves as a **floor pass** when every
     applicable dimension is at or above the rubric floor, no criterion is below the
     criterion floor, and the file is at its last escalation round: its recorded
     attempts have reached the full escalation budget, the `escalation` settings'
     `rounds` times `attempts_per_round`. A floor pass records a
     shortfall for each dimension still below target and names them in the result's
     `floor_pass_dimensions`; the report shows them.
   - `return_work(handoff_id, issues, targeted)` refuses while a departure on the
     handoff is `open`. It returns the handoff and the file, sets the Coder `idle`,
     records a fix attempt, posts the issues and target dimensions to the Coder, and
     owes the Coder a wake-up. A return counts as one fix attempt.
   - `accept_incomplete(handoff_id, reason)` refuses while a departure on the handoff is
     `open` or `pushed_back`. It refuses an empty reason, a handoff without
     `review_compare`, and a handoff that carries no open issue from the Coder and
     whose file has no open issue. It marks the file `incomplete` and releases it, marks
     pushed-back departures of the file `reworked`, releases the Coder, and opens a
     deferral of kind `file`, which records the open issue strings and issue ids it
     found. The Manager decides that deferral. It uses no fix attempt.
5. After a return, the Coder hands off again. The Lead scores again with `targeted`,
   compares, and calls `attempt_record(file_id)`. It refuses until a handoff has replaced
   the returned one and the file's latest handoff has a Lead score. See "Scoring and
   review" in [03-scoring-and-review.md](03-scoring-and-review.md).

## Module review

`module_review(module_id, outcome, notes, disagreement_notes, scores)` belongs to the
Manager of the module's phase.

- `accepted` refuses unless every file of the module is settled (see "Files and
  claims"); either the Coders' file runs cover the module (below), or a passing test run
  of scope `module` for the module, or of scope
  `phase` in the phase, exists after the module's last file decision. For either scope,
  each test path of this module must be held by the target of such a run. Separate passing
  runs may each hold part, such as one run per test suite; a run combines with others only
  on the files its target surely holds. The default target and a folder
  or file that holds them all count. Targets compare as paths, so `.`, `./tests`
  and the Go pattern `./tests/...` hold what `tests` holds. The ledger refuses a target
  only when it is sure: an existing folder or another file that does not hold the test
  file, or a `::` selector on a file. It accepts a form it cannot resolve, such as a name
  filter, a glob, a regex, or an import path. When passing runs used refused targets, the
  refusal names the target it needs, which for Go tests is a package pattern. The run must
  pass at least one test with no errors; `disagreement_notes`
  holds a non-empty note, keyed by `file_id`, for each approved file whose self and
  Lead scores disagreed; and `scores` rates completeness, integration, and open items
  from 1 to 10, with a reason below 9.
- `accepted` also refuses while a departure in the module waits on the Lead or the
  Manager, or is pushed back and not reworked.
- `returned` sets the module to `returned`, posts the review's notes and the
  per-file `disagreement_notes` to the Lead's inbox as a message from the Manager, and
  owes the live Lead a wake-up whose pointer names `message_inbox`. The message stays
  in the inbox when the Lead has ended, for the Lead that replaces it. When the Lead has
  ended, the result says so, and the Manager starts a new Lead. `brief_get` for the
  Lead returns the module's latest review as `returned_review` (`review_id`, `outcome`,
  `notes`, `file_notes`, `created_at`) while that review is the latest and was returned;
  it is `null` otherwise.
- `accepted` also sets the module to `approved`, so the run panel shows it done once its
  files are.
- After an accepted review, the Manager releases the Lead with `agent_release`.

The Coders' file runs cover a module, so no module run is needed, only when all of these
hold:

- The module has a test file. For each one (except the deleted test of an `incomplete`
  file), the latest finished file run of it passed.
- That run used the command the module scope builds for the same file today, and the
  command holds `{target}`. A different `test_command_by_scope` for `module`, or a
  command with no `{target}`, cannot prove coverage.
- Its fingerprint still matches: `HEAD` and the contents of the file, its test, its
  products, and the files it depends on, directly or through another dependency. A host
  outside git has no fingerprint.
- No source or test file of the module names a file of the phase outside that set (its
  file name without the extension; the folder name for `__init__`, `index`, or `mod`).
  The check reads Python, JavaScript, TypeScript, and Rust. A tested file in any other
  language needs a module run, because it can use a file without naming it.
- No `module` or `phase` run of this module that failed is newer than those file runs.

The `approve` or `accept_incomplete` that settles the module's last file returns
`tests_owed`: the test files that still need a module run, empty when the file runs cover
the module. The Oracle's full run does not change.

## Phase hand-up

`phase_update(phase_id, "handed_up")` refuses while a change request on a file of the
phase is `accepted` and not completed, while a Lead of the phase is live, and
unless every module of the phase has an accepted `module_review` newer than its last
file decision. It records `handed_up_at` and owes the Oracle a wake-up.
The Manager then posts its phase report to the Oracle.

## Phase review and approval

`phase_review(phase_id, outcome, notes, low_score_notes, scores)` belongs to the Oracle,
for a phase in `handed_up`.

- `accepted` refuses unless the Oracle recorded a clean `tests_run(scope="full")`
  after the hand-up. The refusal names the scope and the command it needs, and the
  latest full run since the hand-up: still running, or not clean with its reason. When
  the profile sets `build_command` or `build_command_by_path`, the clean full run must
  also have built with those commands (the full run runs them after its tests; see [06-ledger-server.md](06-ledger-server.md)),
  and a failed build refuses with the build's command, exit code, and the last 2,000
  characters of its output. A full run made before the build commands were set, or with other build commands, does not
  count; no approved or incomplete file of the phase lacks a test file while
  the code graph anchors a function or class in it (a file whose path no longer exists,
  and a file claimed with `no_test_reason`, are exempt); `low_score_notes` holds a
  non-empty note, keyed by `file_id`, for each file whose latest Lead review has a
  dimension below the target; and `scores` rates completeness, integration, and open
  items from 1 to 10, with a reason below 9.
- `accepted` also refuses while a departure of the phase is neither signed off nor
  reworked.
- `returned` sets the phase back to `working`, posts the review's notes and the
  per-file `low_score_notes` to the Manager's inbox as a message from the Oracle, and
  owes the live Manager a wake-up whose pointer names `message_inbox`. The message stays
  in the inbox when the Manager has ended. `brief_get` for the Manager returns the
  phase's latest review as `returned_review`, the same fields as for a returned module
  review, so a resumed Manager recovers the reason from its start calls.

`phase_update(phase_id, "approved")` refuses while a deferral on a file of the phase is
open, while a change request on a file of the phase is not verified or declined, and
without an accepted `phase_review` since the hand-up. It approves the
phase, then releases the Manager and every live agent under it and stops their
sessions.

Approval then commits the phase, so each approved phase is a clean checkpoint while
later phases keep editing the tree. With `commit_phases` on (the default), the ledger
runs `git add -A` and `git commit -- <paths>` on the phase's own paths only: every file
and test file claimed in its modules, superseded and deleted ones included, and every
old path a move left (`file_moves`). Each path has one owner, so no other phase's work
goes in. The message is `<phase name>: <first line of its goal>` (or "approved
phase") with a line saying sentinel-swarm made it, and the host's commit hooks run.
It does not commit, and says why, when the repo is not a git repository, HEAD is
detached, the run works on the base branch, the phase has no files, or nothing
changed. A failed `git add` or commit, such as a hook refusing, leaves the approval
standing. `phase_update` returns the outcome as `commit` (`committed`, and `sha`,
`branch`, `paths`, or `reason`), and an agent event records it.

## Settling a file and closing a run by the Oracle

- `file_accept_incomplete(file_id, reason, evidence)` is the Oracle's. It settles a file
  that cannot hand off but is verified another way, such as a binary file covered by an
  approved export and its round-trip tests. `evidence` is a non-empty list of passing
  test run ids of the run. It refuses a file that is already settled. It marks the file
  and its products `incomplete` and releases them, marks a submitted handoff
  `incomplete`, releases the file's Coder, closes the waits on the path, and records an
  agreed deferral of kind `file` with the reason and the evidence. `module_review`
  counts the file as settled, and the module is approved when no file of it is pending.
- `run_close(outcome, files_incomplete)` closes a run that `run_finish` cannot. The
  Oracle calls it, or the run's owner runs `mcp/launch/ledger.py close [--file
  ID=REASON ...] <outcome>` from a terminal. `files_incomplete` names every unsettled
  file as `{"file_id", "reason"}`; it refuses an unnamed unsettled file, a settled one,
  and an empty reason. It skips every other gate. It settles stray releases and
  deferred files, records each named file as incomplete with its reason, drops the
  queued spawns, sets the run to `closed` with `outcome` and `closed_by` (`oracle` or
  `launcher`), releases every agent and stops their sessions, writes the report, and
  releases the run lock (as soon as the run is closed, before the report is written, so a
  report that fails to write never leaves the repo locked). Called by the Oracle, the server then stops the Oracle's
  session and exits, as after `run_finish`. From the launcher it also stops a
  background Oracle session, and the server exits after `idle_exit_minutes`.

## Finish

`run_finish(outcome)` refuses while any phase is not approved, any file claim is live,
any directive is open, any deferral is open, any change request is not verified or
declined, or any departure is neither signed off nor reworked. It also
refuses, when the host has a Driver available, while no exploration has ended clean
since the last fix wave, unless the loop stopped on a stop rule whose directive is
resolved, or the user decided to go without the Driver: see "Explorations" below. It then
sets the run to `finished`, releases every live agent except the Oracle, builds the
report, and closes the Oracle's row. The
ledger server then stops the Oracle's background session and exits. See "What stops
when" in [05-sessions.md](05-sessions.md).

## Explorations

- The Driver builds the app at the start of each exploration, then runs and tests that
  build. It exists only when the host has cartographer and a driver plugin installed;
  see "Driver" in [01-roles.md](01-roles.md). Only the Oracle sends requests.
- Fixes start while the Driver still explores. The Oracle sees each issue as the Driver
  records it and starts work on it at once: when a fix phase for that module is already
  running, a Coder joins it; otherwise the Oracle starts a new Manager, Lead, and Coder
  for that bug. When the exploration ends and every fix agent has finished, the Driver
  builds and retests. Fix agents run unit tests only.
  - The Oracle asks a running module for a new Coder with a message to its Manager. The
    Manager asks the Lead. Only the Lead can brief the Coder, and only for a file its
    module claimed for that name.
  - The Driver tests the app it built at the start of the exploration, never a dev
    server that reloads on edits. `pre_shell` limits the Driver's shell to
    the build commands, and `profile_set` refuses a build command that serves or watches.
    Not checked: the URL a driver plugin opens. web-driver navigates to any URL the
    Driver passes, so a dev server someone left running passes every check, and a web
    build that must be served over HTTP has no allowed server to run.
  - A failed build is recorded at once as a finding with the build log, which ends that
    exploration, and the retest starts with a build.
- Every wave starts from a new plan and new agents, including a fix wave planned from a
  Driver exploration. A review fix inside a wave, such as a return or a pushback,
  resumes the existing agents. The Oracle groups the issues by module, one fix phase per
  module.
- Fixes always name their finding ids, so every role works from the same ids and can
  follow the plan. While the run has an open finding, every brief the Oracle creates
  passes `finding_ids` explicitly: the ids it fixes, or an empty list for a brief that
  fixes none. `brief_create` refuses a missing `finding_ids` with a message that lists
  each open finding's id and title, and refuses an unknown id. The brief stores the
  list, and a child's brief inherits its parent's list unless it names its own. The fix
  gates below apply to every list.
  - An open finding is the latest finding of a fingerprint that no later `done`
    exploration left out, and whose fingerprint has not hit a per-finding stop rule. An
    empty list is stored as no list. The Driver's own brief from `drive_request` passes
    an empty list.
  - The ids are visible to every role: `brief_get` returns `findings`,
    the id, fingerprint, title, severity, area, steps, expected and actual result, and
    evidence paths of each finding the brief names;
    `status_tree` returns `open_findings` and `fixes`, each brief that names findings
    with their ids and titles; and the report's Explorations section shows each
    finding's id and a "Fixes" list.
  - A fix Coder reads each finding's evidence from `brief_get`, not from its parent's
    retelling. The fix works on a fresh claim: `brief_create` refuses a Coder brief
    whose findings, named or inherited, were recorded after the file's claim, so the
    Lead runs `release_file` and `claim_file` for the fix Coder.
- Each request carries a focus list the Oracle writes. The first exploration covers
  every PRD feature; each later one covers the features the last wave touched, every
  open issue to recheck, and a quick smoke pass over everything else; the final clean
  exploration is a full pass. The Driver first replays recorded routes with `map-test`
  to recheck earlier findings, then runs `map-explore` with the focus list as its goal.
  The Driver's `pre_skill` hook records `drive_requests.map_test_at` when the Driver
  invokes `map-test` or `cartographer:map-test` in its open exploration, and denies
  `map-explore` or `cartographer:map-explore` while it is empty. No override rule
  covers it.
- `drive_request(focus)` is the Oracle's call. It refuses an empty focus list, a host
  with no Driver available, a run with an open `[driver-unavailable]` directive or one
  resolved `declined`, an earlier exploration that is still open
  (`drive_requests.state = 'open'`), and a Manager, Lead, or Coder still live in the
  run: a new exploration starts only after every fix has finished. It writes the
  Driver's brief and starts its session the same way `brief_create` and `agent_spawn`
  do, under the name `driver-e<ordinal>`, and returns the loop's current status. When the
  brief or the start is refused, the request is abandoned, so it never blocks the next
  `drive_request`. A queued start leaves the request's `agent_id` empty until
  the queued Driver makes its first exploration call, which links it.
- Every finding has a fixed shape, filled as fully as possible: a fingerprint (the
  check, the location, and what it saw), a title, the steps to reproduce, the expected
  and actual result, a severity (blocker, major, or minor), the area, and the evidence
  (screenshots before and after, the UI tree, log excerpts).
  `drive_issue(request_id, finding)` records one finding as a row in `drive_findings`,
  with the evidence as paths into cartographer's run folder, and owes the Oracle a
  wake-up at once. It refuses a finding with no `fingerprint` or `title`, or with
  another severity.
- No time limit on an exploration. Every 30 minutes the Driver reports its progress to
  the Oracle and keeps working. The Oracle reviews the testing and the steps so far,
  looking for problems that are not obvious bugs, and starts fixes for them. It also
  decides whether the Driver is stuck; if so, it stops the Driver and starts a fix for
  whatever blocked it. `drive_checkin(request_id, covered, steps, notes)` records a
  check-in and owes the Oracle a wake-up. The watchdog does not report the Driver as
  stuck while its check-ins arrive within 30 minutes plus a 5-minute grace; see
  [08-watchdog.md](08-watchdog.md).
- The Driver cannot see wall time, so `drive_issue` and `drive_checkin` return when the
  next check-in is due, as data: `next_checkin_due_at`, the last check-in (or the
  exploration's start, with none yet) plus 30 minutes, and `next_checkin_in_s`, the
  seconds left until then. No sentence is appended to the result. See "Time signal" in
  [05-sessions.md](05-sessions.md). `next_checkin_in_s` stops at 0 once the check-in is
  due, and `drive_done` and `drive_unavailable`, which close the exploration, return
  neither field.
- `drive_done(request_id, blocked=None)` ends the exploration, and the Oracle is woken
  directly: the Driver's own wake-up tells it how the exploration ended. The Driver's
  session is released and stopped once that wake-up goes out. The mechanism:
  - `drive_done` owes the Oracle a wake-up, reason `drive_done`, and returns its call
    as `next`, built by `route_wakeup` like every other wake-up. The pointer names the
    exploration and how it ended, for example `Driver exploration 3 (request 3) ended:
    clean, no findings. Its result is in the ledger.` The outcome is `blocked: <what
    failed>`, `stopped by a stop rule: <reason>` (a stall first, then `(+N more)`), both
    joined by `;`, `clean, no findings`, or `done, <N> finding(s)`.
  - `drive_done` does not release the Driver when it owes that wake-up. The ledger
    releases a Driver whose exploration is closed (`done` or `abandoned`) once it owes
    no unsent wake-up to a live agent: when `post_any` marks its `SendMessage` sent,
    when its own `agent_resume` of the Oracle marks it sent, or when its Stop hook finds
    nothing owed. Release goes
    through the normal release path, so its session stops. The Stop hook blocks the
    Driver while it still owes the wake-up, as for every member.
  - When no wake-up can be owed, because the run has no live Oracle with a session
    name, `drive_done` releases the Driver at once.
  - A Driver whose session dies before it sends the wake-up stays live in the ledger.
    The watchdog reports it as `crashed`, once, whatever its state, and names
    `agent_release` for it; see [08-watchdog.md](08-watchdog.md).
  - A closed Driver that has not sent its wake-up yet never blocks `drive_request` or
    `run_finish`. `drive_request` checks `drive_requests.state` and the live Managers,
    Leads, and Coders, then releases every Driver of the run still live before it
    starts the next one, so the parallelism caps do not count it. `run_finish` releases
    every live agent.

  The Driver passes `blocked`, a short statement
  of what failed, when it cannot continue: a failed build or a device that will not
  boot. `drive_done` refuses `blocked` until the exploration has a finding, so a blocked
  exploration never counts as clean.
- Releasing a Driver, with `agent_release` or `run_finish`, closes its open exploration
  as `abandoned`. The Oracle stops a stuck or crashed Driver this way, then requests the
  next exploration. An abandoned exploration never counts as clean, and it is not a wave
  in the stall count; its findings still count as seen.
- A Driver that fails to load is a normal blocking issue. `drive_unavailable(reason)`
  records that the Driver's plugin servers failed to load. The Driver calls it for its
  own exploration, or the Oracle calls it. It files a `driver` directive for the
  Oracle, `[driver-unavailable] <reason>`, abandons any open exploration, and records an
  error notification for the user. Called by the Oracle, it releases the Driver at once
  and owes no wake-up. Called by the Driver, it owes the Oracle a wake-up, reason
  `drive_unavailable`, with the pointer `Driver unavailable: <reason>. Directive <id>
  waits in the ledger, and the exploration is abandoned.`, returns its call as `next`,
  and releases the Driver once that wake-up goes out, as for `drive_done` above.
  It never turns explorations
  off by itself. While the directive is open, `drive_request` refuses and says why, and
  `run_finish` refuses, as it does for every open directive. The Oracle tries to
  resolve the cause, then resolves the directive:
  - `applied`: the cause is fixed. Explorations resume, and `run_finish` again needs a
    clean exploration or a stop rule.
  - `needs_user`: the directive stays open and blocks the run until the user answers,
    as every `needs_user` directive does.
  - `declined`: the user decided to go without the Driver. The run skips every
    exploration from then on, and `run_finish` no longer demands one.
  - The mechanism: the ledger reads the run's latest
    `[driver-unavailable]` directive. `scheduled` counts as `applied`. A user reply
    through `reply_to` closes the directive but leaves its outcome `needs_user`, which
    counts as `applied` until the Oracle resolves it `declined`. A second call while
    the directive is open returns it and files nothing new.
- **Stop rules.** The loop stops on lack of progress, not a fixed count. A bug still
  there after 3 fix attempts in a row stops getting fixes and goes to the user with its
  evidence. A bug gets at most 5 fix attempts in all. The loop stops when 3 fix waves in
  a row fix nothing, and the Oracle reports what is left. Attempts stay in a row until an
  exploration runs to its end without finding the bug; an abandoned exploration does not
  break the row. The loop also watches for
  patterns of bugs; on one, the Oracle pauses fixes in that area and reports it.
  - The ledger tracks each finding by fingerprint and counts each later exploration
    that still finds it as one fix attempt, however many times that exploration reports
    it. The patterns are a regression (a fixed
    finding returns: a later exploration that ran to its end and did not find it, between two
    that did; an abandoned exploration never looked, so it is not a gap), fixes causing bugs (new findings in the areas of the findings the
    last wave fixed, at least as many as it fixed), and ping-pong (two findings that take
    turns across the last 4 explorations). `drive_done` files each condition as an open
    directive from source `driver`, computed by the pure function `compute_loop_status`
    in `mcp/src/swarm_ledger/drive.py` over every request and finding of the run, and
    deduplicated by its exact reason text.
  - Each directive body starts with `[driver-stop] <reason>` and lists the evidence.
    For a stopped finding or a regression: the title, fingerprint, and area, the fix
    attempts in a row and in all, the explorations it recurred in, and the evidence
    paths. For a stall: every finding of the latest exploration, which is what is left.
  - `drive_done` records each directive's targets in `drive_stops`: the fingerprint for
    a per-finding stop, and each fingerprint the pattern names, with its area, for a
    pattern. `brief_create` and `agent_spawn` enforce the rules on a brief's
    `finding_ids`:
    - A finding whose fingerprint hit a per-finding stop gets no more fixes for the rest
      of the run, even after its directive resolves. A finding that reaches the stop in
      the open exploration is refused too, before `drive_done` files the directive.
    - A pattern pauses fixes in its area: a finding whose fingerprint or area a pattern
      names is refused while the pattern's directive is open. Resolving the directive
      lifts the pause.
- The loop ends on a clean exploration (no finding) or on a stop rule, whichever comes
  first.

### Notifications

The user is notified of the events below. Each event is one notification type with its
own switch, `notify_events.<type>`; see "Setting" below. See "What the Oracle tells the
user" in [04-agreements.md](04-agreements.md).

| Type | Recorded by | Event key | Level |
|---|---|---|---|
| `driver` | `drive_done`, `drive_unavailable`, and the watchdog's Driver reports | `drive_done:<request_id>`, `drive_unavailable:<directive_id>`, `directive:<directive_id>` | done, warning, or error |
| `needs_user` | `directive_resolve(needs_user)`, `user_ask`, and the watchdog's `needs_user` report | `needs_user:<directive_id>`, `directive:<directive_id>` | warning |
| `run_stalled` | the watchdog's `run_stalled` report | `directive:<directive_id>` | warning |
| `run_paused` | `pauses.record_pause`: `run_pause`, `ledger.py pause`, the usage-limit pause, the config pause, and the watchdog's own pause | `pause:<event_id>` | warning |
| `pause_reminder` | the watchdog's reminder (a server log line; records nothing) | none | none |
| `run_resumed` | the watchdog's clear-check resume | `resumed:<paused_at>` | done |
| `oracle_unreachable` | the watchdog, for an Oracle that cannot take its findings | `oracle_unreachable:<directive_id>` | warning |
| `rubric_floor` | `attempt_record`, for an issue that ends round 3 below the floor | `issue:<issue_id>` | error |
| `phase_approved` | `phase_update(approved)` | `phase_approved:<phase_id>` | done, or warning when the phase commit was tried and failed |
| `module_approved` | `module_review(accepted)` | `module_approved:<review_id>` | done |
| `run_finished` | `run_finish` and `run_close` | `run_finished:<run_id>` | done, or warning when `run_close` leaves files incomplete |

- **Driver events.** `drive_done` records at most one notification per exploration, in this
  order: `blocked` (error), a stop rule it filed a new directive for (warning), or a
  clean exploration (done). Among new stop rules, a stall comes first, and its message
  lists what is left. An exploration with findings and no new stop rule records none.
  `drive_unavailable` records one (error) per directive it files, for example `Driver
  unavailable: <reason>. Explorations wait until it is fixed or you decide to go
  without the Driver`. The watchdog records one for each new report on a Driver
  session: `crashed` (error) or `driver_overdue` (warning).
  `driver_overdue` is the Driver's stuck report; the watchdog never reports a Driver as
  `stuck`. See [08-watchdog.md](08-watchdog.md).
- **Phase, module, and run events.** `phase_update(approved)` records `Phase <id>
  (<name>) approved` once the phase commit has run, followed by `, committed as <sha>`
  or, when `commit_phases` is on and the commit did not happen, `, not committed:
  <reason>`. `module_review(accepted)` records `Module <id> (<name>) accepted by
  <Manager>`; its switch is off by default, because a run accepts many modules.
  `run_finish` records `The swarm run finished: <outcome>`, and `run_close` records `The
  swarm run closed by <oracle or launcher>: <outcome>`.
- **Dedupe.** The `notifications` table keeps one row per run and event key, the keys
  in the table above. A repeat of the same event records nothing and notifies no one. A
  type with no channel records no row, so the run report lists only the notifications of
  types that are on.
- **Message.** One line, at most 199 characters, with no markdown. It leads with what
  the user acts on, for example `Driver done: exploration 3 clean, 0 open bugs, 4 fixed
  this run`, `Driver stopped: 3 attempts in a row with no progress on <finding title>
  [<fingerprint>], seen in explorations 1, 2, 3, 4 (+1 more)`, `Driver loop ended: 3
  explorations in a row fixed nothing; 2 left: <title>; <title>`, `Driver blocked:
  exploration 2 cannot continue: the build failed`, or
  `Driver overdue: driver-e2, exploration 2 has had no check-in for 41 minutes`.
- **No OS notification.** The plugin shows no desktop notification of its own. Claude
  Code's `PushNotification` is the only way a notice reaches the user from the ledger.
- **Recorded without a push.** A `needs_user` report on the Oracle's own session and an
  `oracle_unreachable` notice record a row and owe no push, because the Oracle cannot
  send one then. The run report lists them.
- **Push path.** When the type's channels include `push`, the notification also records
  a push the run's Oracle owes. A type that is off, or whose list lacks `push`, owes no
  push, so the Oracle's Stop hook never asks for one. The Oracle's watchdog `Monitor` prints the call once, which wakes
  the Oracle:
  `PushNotification(message="<message>", status="proactive")`. The Oracle's Stop hook
  blocks until `post_any` sees a `PushNotification` call from the Oracle. Any call
  counts as sent, whatever its result text, because Claude Code answers "Not sent —
  this terminal is active" when it judges the user is at the machine. A call pays the
  debt whose message it matches, or else the oldest one.
- **Setting.** `notify: [push]` in the settings file is the default channel list.
  `notify_events` switches each type: `true` uses the `notify` channels, `false` sends
  nothing, and a list such as `[push]` uses only those channels. An older file's `os`
  channel is ignored, so `[os]` means no channel. A missing key uses its
  default, and every type defaults to on except `module_approved`. One resolver,
  `settings.channels_for(type)`, gives each call site the channels. See
  [11-setup-and-settings.md](11-setup-and-settings.md).

## Pause and resume

- When only the user can unblock the run, the Oracle calls `run_pause(reason)`. The run
  becomes `paused`, the Stop hook lets the Oracle stop once it owes the user no
  `PushNotification` call, and every gate still applies.
  The Oracle tells the user once what to fix.
- Every whole-run pause notifies the user with its reason, the Oracle's and the
  watchdog's own alike: `run_pause` records a `pause:<event_id>` notification at level
  warning, "Run paused: <reason>. Say continue or run /sentinel-swarm:resume to continue
  it.", and owes the Oracle's `PushNotification` when the `run_paused` channels include
  `push`. While the run stays paused, the watchdog logs a reminder every
  `watchdog.remind_minutes`, unless `pause_reminder` is off. See "Reminders" in
  [08-watchdog.md](08-watchdog.md).
- **Clear-checks.** A pause can name the check that clears it:
  `run_pause(reason, clear_check=...)`. The run records the check in
  `runs.pause_check`, with `runs.paused_at`. The watchdog tries the check on each pass
  of the paused run, and when it passes, it sets the run back to `active`, records the
  agent event "the watchdog resumed the run: <check>" from `paused` to `active`, files a
  `watchdog` directive that tells the Oracle to arm its Monitor again and continue, and
  notifies the user ("resumed:<paused_at>", level done, type `run_resumed`). `run_pause` refuses a check
  name it does not know. A paused run with a clear-check keeps the ledger server up past
  `idle_exit_minutes`. The checks live in `pauses.CHECKS`, one `ClearCheck` each (a
  name, a label, and a function of the repo root, the check's argument, and the time),
  so a new check is one entry. `runs.pause_check` holds the name, or `<name>@<argument>`:

  | Check | Passes when |
  |---|---|
  | `config_parses` | the config file `~/.claude.json` (under `CLAUDE_CONFIG_DIR` when set) parses as a JSON object |
  | `usage_limit@<reset time>` | 2 minutes have passed since the reset time. Only the watchdog sets it; `run_pause` takes `config_parses` alone |
- **A usage-limit stop.** When the account hits its usage limit, every session stops at
  once, and the last `assistant` or `user` record of its transcript is an assistant record
  with `isApiErrorMessage` and `error: "rate_limit"`, such as "You've hit your weekly limit · resets Nov 18, 6am
  (America/Los_Angeles)". Before each scan of an active run, the watchdog reads each live
  agent's transcript tail; when any ends in such a stop that is newer than the run's last
  resume, it pauses the whole run with the reason "the account hit its usage limit
  (<message>); <n> session(s) stopped on it", instead of raising `needs_user`, `blocked`,
  or wake-up findings for the stopped sessions. It reads the reset time from the message
  (`resets 3pm`, `resets 3:30am`, or `resets Nov 18, 6am`), in the machine's local time,
  and names `usage_limit@<that time>` as the clear-check; a message it cannot read
  pauses with no clear-check, for the user's `ledger.py resume`. When the check passes,
  the run resumes as above, and the watchdog also owes each stopped agent but the
  Oracle a wake-up from the Oracle (`usage_limit_reset`), which the Oracle's mod
  delivers at its next ledger call, so the stopped sessions continue.
- When only some phases are blocked, the Oracle calls `run_pause(reason, phases=[...])`
  instead. The run stays `active`; only the named phases get a `paused_at` and
  `pause_reason`. `agent_spawn` refuses a brief whose `phase_id` names a paused phase.
  `plan_unlocked`, the Oracle's Stop hook, and the watchdog's stall check all treat a
  paused phase's handoffs, claims, and unlocked state as waiting, not as pending work,
  so they neither nag the Oracle nor report a stall over it. `phase_resume(phase_ids)`
  clears the pause on named phases once the blocker is gone. `phases=[]` names no phase,
  so `run_pause` refuses it; leave `phases` out to pause the whole run.
- **A pause holds the members.** While the whole run is paused, each Manager, Lead,
  Coder, and Driver finishes the turn it is in and starts no other one:
  - Its Stop hook never blocks. A step it still owes becomes a `held_stop` wake-up to
    itself, which it takes after the resume.
  - `self_owed` answers it no wake-up, and `owed` answers no sender one.
  - `pre_send_message` denies every `SendMessage` of the run's sessions.
  - `agent_spawn` queues the spawn, and `agent_resume` refuses.

  The Oracle still takes the wake-ups it owes itself, such as a user's directive.
- **A stop from the user.** `mcp/launch/ledger.py stop [--reason <text>] [--sender
  <name>] [--source ...] [--repo <root>]` halts the run at once so the user can take over.
  It pauses an active run as `pause` does, and clears the clear-check of a paused one, so
  the run cannot resume by itself. It then stops every session of the run with `claude
  stop`, the Oracle's last, and the processes their tools started (see release in
  [05-sessions.md](05-sessions.md)). It parks each member it stopped with the reason "the
  user stopped the run", and makes a second pass for a session that started during the
  first. It leaves an interactive session and its own session running and names them. It
  prints `stopped` and `failed`, and exits 1 when a stop failed, leaving that agent
  unparked, or when no run is live. A resume, by `ledger.py resume` or by `run_start`,
  starts the Oracle's wake count again, and
  owes each agent it parked a `user_stop` wake-up that says the user may have changed
  files, so `resume_parked` brings it back. The watchdog resumes the stopped Oracle for
  the resume's directive.
- **A pause from the user.** The user pauses a live run without the Oracle, for example
  to leave, with `mcp/launch/ledger.py pause --reason <text> [--sender <name>]
  [--source outside_session|user_chat|skill] [--repo <root>]`. It pauses through
  `pauses.record_pause`, as `run_pause` does: the run becomes `paused` with the agent
  event on the Oracle, the `pause:<event_id>` notification, and the Oracle's owed push.
  The pause reason ends "(paused by <sender>)", with sender "the user" by default. It also
  files an open directive from `--source` (default `outside_session`) that tells the
  Oracle who paused and why, so the Oracle learns of the pause at its next
  `directive_inbox`, and the Oracle's watch listener ends as it does for an Oracle pause.
  It exits 1 when no run is live, the run is already paused, or the reason is empty. It
  pauses the whole run only, never a phase.
- **A resume from the user.** `mcp/launch/ledger.py resume [--sender <name>] [--repo
  <root>]` resumes a paused run without the Oracle's `run_start`. It sets the run back to
  `active`, clears any clear-check, records the agent event "<sender> resumed the run"
  from `paused` to `active`, and files a `watchdog` directive that tells the Oracle to arm
  its Monitor again, continue, and resolve it and any open pause directive. It also owes
  the Oracle a wake-up from itself (`run_resumed`) that says the run resumed and names the
  Monitor call, which the Oracle's mod delivers from its `self_owed` poll; a resume by a
  passed clear-check owes the same one. See "Recipient-side delivery" in
  [05-sessions.md](05-sessions.md). The watchdog's wake path also delivers the directive.
  Because the
  server exits while a run stays paused, the command starts the ledger server (`ensure_server`)
  so the watchdog runs. It exits 1 when no run is live or the run is not paused. When the
  Oracle's session is gone, `/sentinel-swarm:resume` starts a new one instead.
- The user's next message, or `/sentinel-swarm:resume`, leads the Oracle to call
  `run_start`, which sets the run back to `active` and clears any clear-check. A scoped pause does not touch the
  run's own state, so it never needs `run_start` to clear it; only `phase_resume` does.
- `run_start` on a live run whose Oracle session is gone binds the Oracle's name to the
  calling session, moves the live children and briefs to it, and returns the run with
  `resumed: true`.
- One swarm runs per repo. `run_start` refuses while the run's Oracle still runs in
  another session, and refuses when it cannot list sessions to check.
- A run resumes only on the same machine: the records are local.

## Git in the host repo

- The whole swarm works on the checked-out branch, in one working tree. No role commits
  or pushes: `pre_shell` refuses both. The ledger itself commits an approved phase's own
  claimed files on the run branch (`commit_phases`, on by default), never on the base
  branch. Nothing pushes; the user pushes, and commits whatever a phase commit left out.
- `repo_check(fetch)` reports the branch, a clean tree, the dirty paths, the base
  branch (the `base_branch` setting, else `main`, else `master`), ahead and behind
  counts against the base and the upstream, `obvious_start`, and one line of `advice`.
  It records the result on the run.
- `obvious_start` is true when the tree is clean, the checkout is on the base branch,
  and it is not behind its upstream. The Oracle then calls `repo_branch_create(name)`,
  which refuses unless the last check reported `obvious_start`, the tree is still clean,
  and no Manager, Lead, or Coder of the run is live.
- Otherwise the Oracle asks the user, naming the reason: uncommitted changes, another
  branch, behind the remote, no base branch, or no git repo. A
  headless Oracle records its assumption in the guidelines and proceeds.
- `agent_spawn` refuses a Manager until the run has a recorded `repo_check`. It does not
  require `obvious_start`.
- No agent works in a git worktree, so nothing needs a merge and the repo has one copy
  of the code graph. Each hand-up saves a version in the records folder, since commits
  are not available.
