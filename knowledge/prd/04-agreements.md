# Agreements

## Change requests

A change request is a ledger record plus a wake-up to the right agent. It closes only
with verified evidence.

| Tool | Caller | Effect |
|---|---|---|
| `cr_open(path, body)` | Any role | Routes to the file's live owner, else its module's live Lead, else its phase's live Manager, else the Oracle. Refuses a path no module plans, and a caller who is the recipient. Owes the recipient a wake-up |
| `cr_accept(cr_id, accept, reason)` | The recipient | `open` to `accepted` or `declined`. A decline needs a reason. Owes the requester a wake-up |
| `cr_complete(cr_id, notes)` | The recipient, or, once the recipient has ended, its nearest live ancestor | `accepted` to `completed`. A Coder recipient needs its own passing file-scope test run of the path or its test file since acceptance. Any other recipient, and an ancestor standing in, needs such a run by anyone, or an approved handoff of the file since acceptance. For a file with no `test_path`, any recipient needs instead the file's latest handoff submitted since acceptance, `submitted` or `approved`, recorded as `evidence_handoff_id`. A test run is since acceptance when its id is above the newest test run id at acceptance, which `cr_accept` records as `accepted_test_run_id`, so the order does not depend on the clock; a request accepted before that column existed compares `created_at` with `accepted_at`. Evidence on any later file with the same path in the run counts as evidence on the request's file. A granted `cr_complete` override for the request stands in for the evidence (see "Overrides"). Owes the requester a wake-up |
| `cr_verify(cr_id, ok, notes)` | The requester while it is live, else its nearest live ancestor | `completed` to `verified`, or back to `accepted` with the notes and a wake-up to the recipient, whose next `cr_complete` needs evidence newer than the evidence that failed |
| `cr_list(state)` | Any role | The requests the caller opened or received. The Oracle sees every request in the run |

- `handoff_submit` refuses while a Coder's accepted request on the file is not
  completed, except on a file with no `test_path`: there the handoff is the request's
  evidence, so it must not wait on the request. `approve`, `phase_update(approved)`, and `run_finish` refuse while a
  request in their scope is `open`, `accepted`, or `completed`.
- Releasing an agent, by `agent_release` or automatically (`approve`,
  `accept_incomplete`, `phase_update(approved)`, `run_finish`), hands every `open` or
  `accepted` request addressed to it to its nearest live ancestor. The ledger posts that
  ancestor a message that names the request and the next call. A released agent never
  strands a request, and no release refuses because of one. `completed` requests stay
  with the recipient, since `cr_verify` belongs to the requester's side.
- A claim of a path that supersedes an earlier file on it moves every `open`, `accepted`,
  or `completed` request on the superseded files to the new file. The request keeps its
  recipient and requester. A `verified` or `declined` request stays where it is. The same
  claim moves the unacknowledged Coder brief of the new claim's Coder, and the unsettled
  dependents' `depends_on` rows, to the new file; see "Files and claims" in
  [02-run-lifecycle.md](02-run-lifecycle.md).
- `phase_update(handed_up)` refuses while a request on a file of the phase is
  `accepted`, naming each request and its recipient. The Manager closes it, or has the
  recipient close it, before the phase hands up.
- The report lists each request with its reason, decision, work done, evidence test
  run, and verification.

## Departures

A departure records a break from the guidelines. The guidelines are a target, not a
first-pass gate: an agent may get something working first, and the review cycle moves
it toward the guidelines.

- A Coder lists departures in `handoff_submit`. Each becomes a row linked to the
  handoff, in state `open`, waiting on the Lead. An open departure the Coder recorded
  earlier for the file, with no handoff yet, joins the new handoff too.
- A new `handoff_submit` for a file supersedes the file's earlier `submitted` handoffs
  (see "Handoff" in [02-run-lifecycle.md](02-run-lifecycle.md)). The ledger closes each
  departure still `open` on such a handoff, and waiting on the Lead, as `superseded`,
  with the replacing handoff in its reason. It cannot judge whether the departure still
  applies to the new code, so the Coder records each one that does, in the new
  `departures` list or with `departure_record`; the result of `handoff_submit` lists the
  closed ones. A departure the Lead already decided keeps its state and its place in the
  sign-off chain. A superseded departure takes no decision and blocks no gate.
- `departure_record(body, file_id, guideline_id)` records one outside a handoff: a
  Coder for its own file, a Lead, Manager, or Oracle for work in its scope. A Coder's
  departure waits on the Lead, a Lead's on the Manager, and a Manager's on the Oracle.
  A departure the Oracle records is signed off at once.
- A departure passes up a sign-off chain: the Lead, then the Manager, then the Oracle.
  `departure_decide(departure_id, decision, reason, solution)` takes `agree` or
  `push_back`, and only the next level may call it.

| State | Waits on | `agree` moves it to |
|---|---|---|
| `open` | The file's Lead, or the recorder's parent level | `lead_agreed`, or the next state up |
| `lead_agreed` | The phase's Manager | `manager_agreed` |
| `manager_agreed` | The Oracle | `signed_off` |

- Every decision needs a reason, and `departure_decisions` keeps each one.
- A pushback needs a suggested solution and sets `pushed_back`.
  - A Lead pushback is a return. The Lead calls `return_work` next, and it counts as a
    fix attempt. A Lead pushback on a file that is already released resumes the chain
    like a Manager pushback.
  - A Manager or Oracle pushback resumes the chain below the decider, down to the same
    Coder. The ledger reopens the file for that Coder, even after approval, and refuses
    when another live claim holds the path. It un-releases the agents below the
    decider, records a fix attempt, posts the departure, decider, reason, and solution
    to each, sets the module to `returned` and a handed-up phase to `working`, and owes
    a wake-up from each level to the next. The result's `next` is the decider's
    wake-up.
  - A pushback on a file whose handoff is still `submitted` returns that handoff.
  - A pushback on a departure with no file resumes the chain to the recorder but blocks
    no gate, since no approval can mark it reworked.
- Approving the reworked file's next handoff, or accepting it as incomplete, marks the
  pushed-back departure `reworked`.
- The Manager accepts a module only after it decides every departure in the module. The
  Oracle accepts a phase, and finishes the run, only after every departure is signed off
  or reworked. A `superseded` departure counts as settled.

## Shortfalls

`shortfall_record(body, file_id)` records a solution that works but that nobody found
better. Any role may call it. It needs no decision, and the report lists it for work
outside the run.

## Deferrals and scope changes

- Any agent can suggest that work happens later, or that the scope changes, with
  `deferral_propose(body, kind, file_id, parties)`. `kind` is required and names what
  changes, from the table below. `accept_incomplete` opens one of kind `file`.
  `file_accept_incomplete` and `run_close` record one of kind `file`, already agreed,
  with the Oracle's or the owner's reason.
- An agreed deferral of kind `phase`, `plan`, or `prd` on a file moves its remaining
  work out of the plan, so the file counts as settled: `module_review(accepted)` marks
  it `incomplete` and releases it. See "Files and claims" in
  [02-run-lifecycle.md](02-run-lifecycle.md).
- A suggestion takes effect only when the responsible level agrees.
  `agreement_decide(deferral_id, "agreed" | "denied", reason, directive_id)` needs a
  caller whose role ranks at or above both the proposer's parent role and the kind's
  level.
- The deferral must also sit in the caller's scope: a Lead decides only in its own
  module, a Manager only in its own phase, and the Oracle anywhere in its run. The
  deferral's file sets its module and phase. A deferral with no file takes the
  proposer's.
- A decision is final: `agreement_decide` refuses a deferral that is no longer `open`,
  so a denial is never flipped to agreed. The proposer files a new deferral to ask again.
- A `prd` deferral also needs a `user_chat` directive of the run created after the
  deferral, named in `directive_id`. The deferral records it.
- Whether the proposer chose the right kind is not checked. A decider who sees the kind
  is too low denies it with that reason, and the proposer files it again.
- An open deferral on a file blocks `phase_update(approved)` for that file's phase. Any
  open deferral blocks `run_finish`.

The responsible level:

| What changes | `kind` | Who agrees |
|---|---|---|
| A file's task or its tests | `file` | The Lead |
| A module's scope, or a contract between files | `module` | The Lead |
| The same, when another module is affected | `cross_module` | The Manager |
| A phase's scope, or a contract between modules | `phase` | The Manager |
| The phase plan, or work moved to a later phase | `plan` | The Oracle |
| What the PRD asks for | `prd` | The user, through the Oracle |

## Disputes

- A dispute is a deferral with `parties`: the agent names on the other side. The
  ledger finds the closest agent that is an ancestor of the proposer and of every
  party, through `parent_agent_id`, records it as the arbiter, and owes it a wake-up;
  the result names the arbiter and returns the call as `next`. Two Coders of one module
  reach their Lead, two Leads of one phase reach their Manager, and two Managers, or
  Leads of two phases, reach the Oracle.
- `agreement_decide` on a dispute accepts only the arbiter, or the Oracle that resumed
  the run under the arbiter's name. The kind and scope checks above do not apply; a
  `prd` dispute still needs the user's directive. An open dispute blocks like any open
  deferral.
- Whether the arbiter decides well is not checked. The ledger fixes who decides and
  that the decision has a recorded reason. The report lists every dispute.

## Overrides

- `override_grant(rule, target_agent_name, target, reason)` is the Oracle's alone. The
  `pre_ledger` hook denies it to any other caller.
- An override is narrow: one run, one rule, one agent, one target, one use. The
  ledger consumes it on first use. `override_consume` matches the caller's run, so an
  unused override from an earlier run never applies to an agent of the same name in a
  later one.
- Three rules take overrides: `write` (the target is the repo-relative path, or the path
  as given for a file outside the repo) in the write gate, `shell` (the target is
  the exact command) in the shell gate, and `cr_complete` in `cr_complete`.
  `override_grant` accepts any rule name; a grant for another rule is recorded and
  never used.
- A `cr_complete` override names the agent that calls `cr_complete`, the recipient or the
  ancestor standing in, and a target that starts with `CR <cr_id>`. The rule may carry a
  description after a colon, as in `cr_complete: <why>`. `cr_complete` looks for
  evidence first. Only when it finds none does it consume the override, and then it
  completes the request with no evidence test run or handoff recorded and notes the
  override id in `completion_notes`. An override that finds evidence stays unused.
- Every override is a ledger record, and the report lists it with its reason.
- The Oracle must not use an override to write a project file itself.
  The Oracle's agent file has no write tool. `override_grant` also refuses a
  `target_agent_name` that names the Oracle itself, so the Oracle cannot grant its own
  session a write or shell override.
- Only the write and shell gates and `cr_complete` ever consume an override. The
  records-folder denial in `pre_write`, the identity stamp in `pre_ledger`, the `Agent`
  denial in `pre_agent` (every role but the Driver, and the Driver outside cartographer's
  `map-driver` and `map-reviewer`), the `Monitor` denial in `pre_monitor`, and the
  `SendMessage` denial in `pre_send_message` and `pre_skill` are unconditional; no
  rule-level exception fits them, so they never check for one.

## Directives

- `directive_submit(source, sender_name, body, reply_to)` steers the run from any input.
  Sources: `user_chat`, `outside_session`, `skill`, `watchdog`, and `driver`. The
  ledger itself writes a `driver` directive for each new Driver stop rule, and one for
  a Driver that fails to load. The second blocks explorations and `run_finish` like any
  open directive; see "Explorations" in [02-run-lifecycle.md](02-run-lifecycle.md).
  `directive_submit` accepts only these spellings. It needs no identity, so an ordinary
  session can call it.
- A directive does not interrupt the agents. A directive from `user_chat`,
  `outside_session`, or `skill` owes the live Oracle a wake-up from itself (reason
  `user_directive`, one at a time) that points it at `directive_inbox()`; the Oracle's
  mod delivers it from the self-wake poll, so an Oracle that stopped to wait for an
  answer, or sits idle, starts a turn within seconds instead of at the watchdog's
  `directive_unread` finding. `directive_inbox`, `directive_ack`, and `directive_resolve`
  settle that wake-up once no open user directive is unread. The Oracle reads
  `directive_inbox()` at
  safe points and turns each directive into a plan change, a guideline change, a brief,
  or a message. It never forwards a directive's text down the tree.
- `directive_inbox()` sets `seen_at` on each open directive it returns the first time.
  The ledger records no other read.
- Every directive carries full authority, whatever its source. The Oracle acts without
  a confirmation step.
- `directive_ack(directive_id, note)` marks an open directive queued: it sets
  `queued_at` and `queue_note`, and sets `seen_at` when the Oracle has not read it. The
  directive stays open, so `run_finish` still refuses it. The note says when or how the
  directive applies. A later `directive_ack` replaces the note and the time. The Oracle
  only, and it refuses an empty note, an unknown directive, and a resolved one. The
  Oracle calls it for a directive it cannot apply at once.
- A directive from `user_chat`, `outside_session`, or `skill` has a visible state, in
  this order: resolved (with its outcome and resolution), waiting on the user
  (`needs_user`), `queued` (with its note and time), `seen` (with the time), or `unread`.
  `mcp/launch/ledger.py directive --status` prints the live run's open directives and
  its 5 newest resolved ones with that state, and the run panel lists them (see
  [17-run-panel.md](17-run-panel.md)).
- `directive_resolve(directive_id, outcome, resolution)` closes it. The outcome is
  `applied`, `scheduled`, `declined`, or `needs_user`, and the ledger refuses any other
  value. The report lists each directive with its source and outcome.
- A `needs_user` outcome keeps the directive open, and its resolution states the
  question for the user. While a directive waits on the user, the Oracle's Stop hook
  lets the Oracle stop, and the watchdog reports no `stalled` (it still reports
  `run_stalled`; see [08-watchdog.md](08-watchdog.md)).
- Every `needs_user` directive notifies the user once, with the question:
  `directive_resolve(..., "needs_user", question)` and `user_ask(question)` record a
  `needs_user:<directive_id>` notification at level warning, "The swarm needs you
  (directive <id>): <question>", shown and owed like a Driver notification, as set by
  `notify_events.needs_user`. The
  watchdog repeats it every `watchdog.remind_minutes` while it stays open.
- `user_ask(question)` is the Oracle's way to ask the user something no directive
  carries. It inserts an open directive with source `oracle`, the Oracle as sender, the
  question as body, resolution, and `question`, and outcome `needs_user`. It refuses an
  empty question and any role but the Oracle. The user answers with a directive whose
  `reply_to` names it, or in the Oracle's session.
- A directive whose `reply_to` names any open directive of the run resolves that
  directive, whatever its outcome, not only a `needs_user` one. The outcome column is
  left as it was, so a `needs_user` question stays readable on the row after the reply
  closes it. The reply reaches the Oracle through `directive_inbox()` as a new open
  directive. The Oracle can also call `directive_resolve` again on a waiting
  directive, for example after the user answers in the Oracle's session.
  `directive_submit` refuses a `reply_to` that names no directive of the run.
- `run_finish` refuses while a directive is open.

## What the Oracle tells the user

| Situation | The Oracle |
|---|---|
| Only the user can unblock it, and the run can continue afterwards | Notifies the user now, with `run_pause` |
| An issue ends round 3 below the floor | Notifies the user now: `attempt_record` records the notification, the ledger server shows an OS notification, and the Oracle's Stop hook blocks until the Oracle sends the `PushNotification` it owes. See "Escalation" in [03-scoring-and-review.md](03-scoring-and-review.md). |
| The Driver finishes, or hits an error | Notifies the user now: the ledger server shows an OS notification itself, and the Oracle's Stop hook blocks until the Oracle sends the `PushNotification` it owes. See "Notifications" in [02-run-lifecycle.md](02-run-lifecycle.md) |
| A phase is approved, or the run finishes or closes | The ledger notifies the user. A module acceptance notifies only when `notify_events.module_approved` is on. |
| Only the user can answer a directive | Resolves it `needs_user`; the ledger notifies the user with the question. |
| Only the user can answer a question no directive carries | `user_ask(question)` in a background run, never `AskUserQuestion`; the ledger notifies the user. The Oracle keeps the rest of the run moving. |
| The watchdog reports a session waiting on the user (`needs_user`) or a stalled run (`run_stalled`) | The ledger has notified the user already. The Oracle keeps the rest of the run moving. |
| It works, but nobody found better: a shortfall or a signed-off departure | Lists it in the final report |

A pause notification states what the user must fix, and that saying "continue" or
running `/sentinel-swarm:resume` continues the run. A Driver notification is the
ledger's recorded one-line message, which the Oracle sends unchanged.

Each notification type has its own switch in `notify_events`. The Oracle owes a
`PushNotification` only for a notice the ledger recorded with `push` among its channels:
a type that is off, or limited to `os`, owes none, and the Oracle's Stop hook never asks
for one.
