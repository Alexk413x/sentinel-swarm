# Scoring and review

The rubric is identical for every scorer. Every number is a setting in
`.claude/sentinel-swarm.local.md`.

## Who scores

- Every file gets two reviews: the Coder's self review and the Lead's blind review.
  With `review: coder`, a fresh Coder's review can take the place of the Lead's; see
  "Review by a fresh Coder".
- A Coder's own scores never pass a file. Only a Lead's review does, or a fresh Coder's
  review of a file it did not change.
- The Manager does not score files. It reviews whether each Lead met its tasks, and the
  files whose self and Lead scores on the approved handoff disagreed.
- The Oracle does not score files. It audits the scores and investigates the low ones.
- `score_record(file_id, ratings, applicable, kind, targeted)` accepts `self` from the
  file's owner and `lead` from the module's Lead only. A `review` record comes only from
  `handoff_submit` with a `no change` result.
- The Lead scores blind, before it sees the Coder's scores. `score_record` refuses a
  Lead review once `review_compare` has run for the file's latest handoff.

## Review by a fresh Coder

The `review` setting is `lead` (the default) or `coder`. Any other value reads as `lead`.
With `lead`, nothing in this section applies. With `coder`, a second Coder session reviews
a file so that the Lead does not have to read and score it. The Lead still decides.

### Flow

1. The author hands off as usual, with its self review. The ledger's wake-up to the Lead
   asks for a review instead of a score.
2. The Lead decides the handoff's departures, then calls
   `brief_create(kind="review", file_id=..., body="")` with a new Coder name and a model
   from `models.coder` (or `default`), then `agent_spawn`. The ledger releases the
   author's session and moves the file claim to the reviewer.
3. `brief_get` gives the reviewer the ledger's fixed instructions, `path`, `test_path`,
   `findings`, and `requirements`: each non-empty line of the original brief's body that
   is not a Markdown heading, fence, or rule, then the contract, then each finding. In this
   mode an author's brief carries `review_note`: add no code comment and no explanatory
   note. `issue_list` hides the author's self-review issues from the reviewer.
4. The reviewer marks every requirement `met`, or `not met` with a file and line, and
   calls `handoff_submit(..., review={result, marks, ...})`:
   - `no change`: every requirement met and no file changed. `review` carries the
     reviewer's own `ratings` and `applicable`, which must pass the pass rule or the floor
     pass. The ledger records them as a review of kind `review` and sets the comparison.
   - `fixed`: a file changed. The reviewer runs the tests, updates the graph, and records
     a self review first.
   - `cannot fix`: `reason`, and at least one requirement `not met`.
5. The ledger's wake-up gives the Lead the result and the handoff, test run, and review
   ids. The Lead reads `handoff_diff` only when a file changed.

### Rules

- `brief_create` refuses a review by any name that wrote the file, held it, or reviewed it.
- The handoff is refused while a requirement has no mark.
- Every handoff rule still applies, including a passing test run on the files as handed
  off.
- A review that removes or weakens a test is refused, against the test file of the handoff
  under review:
  - In every language, each old line of the test file stays, in order.
  - In Python, each old statement also keeps its syntax tree. An addition is a new
    function, class, or import that rebinds no old name, is not a setup, teardown, or
    `pytest_` hook, and is not an `autouse` fixture.
  - The run passes no fewer tests and skips no more than the run of the handoff under
    review.
- The test rules do not detect: a line added inside a test of another language than
  Python, such as an early `return`; a stub that an added import or definition installs as
  a side effect; or source code written to satisfy the tests alone.
- A wrong old test cannot be corrected in a review. The reviewer reports `cannot fix`.
- A handoff gets one review. A second review of it, or of the review's own handoff, needs
  `reason`.
- While a review runs, `approve`, `return_work`, and `accept_incomplete` refuse the
  handoff under review, and it does not count as awaiting the Lead. `agent_release` on the
  reviewer ends the review. Releasing a reviewer that has not acknowledged its brief also
  returns the claim to the author's name.
- `brief_create` refuses a review of a handoff with no test run (a file with no test file)
  or a deletion, and of one with an undecided or pushed-back departure. The Lead reviews
  those itself.

### Gates in this mode

| Gate at `approve` | Satisfied by |
|---|---|
| A review by someone other than the author passes the pass rule or floor pass | `no change`: the reviewer's scores. `fixed`: the Lead's blind score, as with `review: lead` |
| The comparison ran | `no change`: the ledger, at the handoff. `fixed`: the Lead's `review_compare` |
| No open issue, no open change request, departures decided, not a regression, fix classified, files unchanged since the handoff | Unchanged |

`cannot fix` is never approved. The Lead returns the work, or scores it, runs
`review_compare`, and calls `accept_incomplete`.

A `fixed` file keeps the Lead's score because the reviewer wrote part of it. A `no change`
score comes from the model the Lead picked from `models.coder`, which can judge less well
than the Lead's model.

When a `no change` review follows a return and `attempt_record` finds a regression, the
ledger discards both handoffs with that content and restores the one before them.

## Dimensions

Nine dimensions, each with fixed criteria: meets the brief, testing, error handling,
security, architecture, code structure, performance, maintainability, and accessibility.
`mcp/src/swarm_ledger/rubric.py` holds every dimension and criterion key and its text.
`score_record`'s JSON schema lists the same keys, built from it. Design is split
into architecture and code structure.

- A scorer rates every criterion of every applicable dimension. A dimension that does
  not apply, such as accessibility on a back-end file, is marked not applicable with a
  one-line reason.
- Every dimension is scored on every review, including the dimensions a fix did not
  target. `score_record` refuses a Coder or Lead score set whose `applicable` does not
  list all nine dimensions, a dimension marked not applicable with an empty reason, and
  a score set that marks every dimension not applicable. A score set with no rated
  dimension never passes.

## Scale

- Each criterion is rated from 1 to 10.
- A dimension's score is the average of its ratings times 10, from 10 to 100.
- There is no combined score and there are no weights. Each dimension passes or fails
  on its own, and a criterion can fail on its own.
- A rating below 9 needs a reason and a `ref` (file and line). `score_record` refuses
  a rating below 9 that lacks either. The ledger stores each rating's reason with the score.

| Rating | Meaning |
|---|---|
| 9 to 10 | Fully met |
| 7 to 8 | Met, with a minor suggestion |
| 5 to 6 | Partly met |
| 3 to 4 | Not met; must be fixed |
| 1 to 2 | Wrong, unsafe, or missing |

## Module and phase review scores

- `module_review` and `phase_review` take a `scores` list when the outcome is
  `accepted`: one rating from 1 to 10 for each of three dimensions — completeness,
  integration, and open items — with a reason below 9. The ledger refuses an
  `accepted` outcome missing a required dimension, carrying an unknown one, or rating
  below 9 with no reason.
- The scores are the Manager's or the Oracle's own judgment of the module or the
  phase as a whole; they are not derived from the files' rubric scores. They are
  stored on the review record and the report shows them next to that review.

## Thresholds

| Setting | Default | Meaning |
|---|---|---|
| `target` | 90 | The goal for every dimension |
| `floor` | 70 | A fix that drops a dimension below this is a regression |
| `criterion_floor` | 5 | No file passes with a criterion below this |
| `disagreement_gap` | 10 | Two reviews this far apart on a dimension disagree |
| `plateau` | 2 | A smaller gain on a targeted dimension is a plateau |
| `regression_tolerance` | 5 | A drop this large on any dimension is a regression |

- **Pass rule:** every applicable dimension is at or above the target, and no criterion
  is below the criterion floor. `approve` requires it of the Lead review, or the floor
  pass below.
- **Disagreement:** a gap of `disagreement_gap` or more on a dimension, or one score at
  or above the target and the other below it.

## Floor pass

- A file that fails the pass rule still passes when it ends its last escalation round
  with every applicable dimension at or above `floor` and no criterion below
  `criterion_floor`. `attempts.round` counts fix attempts per file, not per issue, so
  it never caps at `rounds`; a file is at its last round once its attempts that did not improve
  reach the full escalation budget, `rounds` times `attempts_per_round`. An improved
  attempt does not count, as in the improvement loop.
- `approve` accepts the handoff then. It records which dimensions passed at the floor,
  as a shortfall for each dimension still below `target`, and the report shows them.

## Issues

- Every rating of 4 or lower, in a self or a Lead review, opens an issue on the file,
  one per open criterion.
- A later Lead review that rates that criterion 5 or higher closes it.
- `issue_close(issue_id, resolution)` closes an issue by hand: the file's Lead, a
  Manager, or the Oracle.
- `approve` refuses while the file has an open issue. `issue_open` records a problem by
  hand. `idea_record` records an idea tried against an issue and its outcome.
- **Blind scoring.** The file's Lead records one score per handoff, and a second score
  for the same handoff is refused. Until the file's Lead has recorded its own score for the file's
  current handoff, `issue_list` hides from that Lead the issues the Coder's self
  review opened for that file. They show once the Lead scores. `run_status` applies the
  same rule to the issues it lists for that Lead.

## The improvement loop

- A score below the target is something to research and improve. The loop stops when
  new scores stop getting better.
- After each fix, `attempt_record(file_id)` compares the last two Lead reviews:
  - **Regression:** a dimension fell by `regression_tolerance` or more and its ratings fell
    by at least two points in total (one rating dropped by one point is not a regression),
    or it fell by any amount and ended below the floor. At the default of 5, two points is
    enough on a dimension of up to four criteria; architecture (five) and security (six)
    need three. The ledger restores the file and test file from
    the previous handoff's saved versions. `attempt_record` does not record the failed
    idea; a role records it with `idea_record` so nobody tries it again.
  - **Improved:** no regression, and a targeted dimension rose by `plateau` or more. The
    attempt does not count against the budget.
  - **Plateau:** anything else.
- `attempt_record` classifies the file's latest attempt for the file's latest handoff.
  It refuses until that handoff replaces the returned one and has a Lead score. It refuses
  a second call for the same handoff, so a repeated call never adds an attempt or restores
  twice.
- A Coder can replace a classified handoff without a return, as after a regression.
  `approve` then needs `attempt_record` again, for the new handoff. The call returns the
  new comparison's outcome. The attempt keeps its first recorded outcome unless the new
  handoff regresses, and counts against the budget at most once.
  The comparison is against the review of the kept version: a review that a regression
  discarded is never the baseline for the next attempt, and a later regression restores
  the latest handoff that no earlier regression discarded.
- A plateau or a regression adds one attempt to each open issue of the file. After
  `attempts_per_round` such attempts, the issue moves to the next round.
- A fix is kept only when it is not a regression, so the file's current version is
  always the best so far.
- A file passes at once, in any round, when it meets the pass rule.

## Escalation

Escalation and the improvement loop are one mechanism: the score history shows when an
issue stopped improving, and it explains to the next layer why the issue arrived.

| Round | Attempts | Who works on it |
|---|---|---|
| 1 | 1 to 3 | The Coder and its Lead |
| 2 | 4 to 6 | The Manager steps in with its resources |
| 3 | 7 to 9 | The Oracle adds its suggestions |
| After round 3 | | The Oracle changes the plan or notifies the user |

- A round ends after 3 attempts that did not improve the score. Only a reviewer's
  return counts, and accepting work as incomplete uses no attempt. `accept_incomplete`
  has its own refusals; see "Lead review" in [02-run-lifecycle.md](02-run-lifecycle.md).
- `issue_escalate(issue_id)` moves an issue to its next round, names the receiver in
  `escalated_to` (the Manager for round 2, the Oracle for round 3), messages it, and
  owes it a wake-up with a pointer, returned as `next`. Only the file owner and the
  owner's parent chain may call it. It refuses an issue already at round `rounds`.
- `attempt_record` advances a round the same way: on a plateau or a regression that
  exhausts `attempts_per_round`, it sets `escalated_to`, messages the receiver, and
  owes it the same wake-up, listed in the result's `escalated`.
- The Manager's resources include its other Leads and Coders, a new Lead, a fresh Coder,
  a stronger model, a higher effort (`brief_create(effort=...)`), and a structural
  change such as a split file or a changed contract.
- An issue opened by hand with `issue_open` starts at round 1 for a Coder or a Lead,
  round 2 for a Manager, and round 3 for the Oracle. An issue a
  self or Lead review opens automatically always starts at round 1.
- A layer with no new idea passes the issue up.
- An issue that ends round 3 below the floor notifies the user now. `attempt_record`
  records it: when a plateau or a regression brings an issue at round `rounds` to
  `attempts_per_round` attempts, and the file's kept Lead review (the earlier one after
  a regression) has the issue's dimension below `floor` or its criterion below
  `criterion_floor`, the ledger records an error notification with the event key
  `issue:<issue_id>`. For an issue with no dimension, any dimension or criterion of the
  file counts. The Oracle owes the `PushNotification`. See
  "Notifications" in [02-run-lifecycle.md](02-run-lifecycle.md).

## Evidence

- Passing tests are the only evidence the handoff requires. Coverage, lint, type checks,
  and security scans support the scores and do not gate.
- The ledger runs the tests and records the result. A report cannot claim a pass that
  did not happen.
