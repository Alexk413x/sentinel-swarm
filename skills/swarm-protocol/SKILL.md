---
name: swarm-protocol
description: Reference for sentinel-swarm. Loads when the conversation mentions sentinel-swarm, the swarm, or its roles (Oracle, Manager, Lead, Coder), and when the user asks what the swarm is, how it works, what the rubric dimensions are, what order a role calls the ledger in, or how to send a live run an instruction.
---

# swarm-protocol

The shared vocabulary, names, tool order, and rubric keys for a sentinel-swarm run.

## Hierarchy

| Role | Count | Owns | Started by | Reports to | Agent file | Color |
|---|---|---|---|---|---|---|
| Oracle | 1 per run | The run and the PRD | The user, through the launcher | The user | `swarm-oracle` | cyan |
| Manager | 1 per phase | One phase | Oracle | Oracle | `swarm-manager` | green |
| Lead | 1 per module | One module | Manager | Manager | `swarm-lead` | purple |
| Coder | 1 per file | One file and its unit tests | Lead | Lead | `swarm-coder` | orange |

## Sessions

Every role runs as its own Claude Code session, with its own row in agent view. No
role starts a subagent except the Driver, which has the `Agent` tool. The `pre_agent` hook
allows the Driver only cartographer's `map-driver` and `map-reviewer`, and denies an `Agent`
call from every other swarm session.

- Each role's model, tools, and MCP servers live in its project agent file,
  `.claude/agents/swarm-<role>.md` in the host repo. `setup` writes the files from the
  plugin's templates, and the user edits them. Its permission mode comes from
  `permission_mode.<role>` in `.claude/sentinel-swarm.local.md`, and is the user's own
  `permissions.defaultMode` when that is empty.
- Every session runs in the host repo root, in one shared working tree.
- Every session starts with the repo's shared ledger server over HTTP and codebase-kg,
  plus the a11y servers when the host has a11y installed. The launcher and
  `agent_spawn` pass them with `--strict-mcp-config`, so no other server loads.
- A child that finishes a step wakes its parent with a cross-session `SendMessage`.
  A parent that has started its children ends its turn instead of waiting in it.
- Release stops a session. A crashed session is resumed with `agent_resume`, which
  keeps its conversation.

## Names

| Role | Pattern | Example |
|---|---|---|
| Oracle | `oracle` | `oracle` |
| Manager | `mgr-<phase name>` | `mgr-p2-api` |
| Lead | `lead-p<phase ordinal>-<module>` | `lead-p2-auth` |
| Coder | `coder-p<phase ordinal>-<module>-<file slug>` | `coder-p2-auth-login` |
| Driver | `driver-e<exploration number>` | `driver-e2` |

A phase name is `p<ordinal>-<slug>`: `phase_add("api")` stores `p2-api` for the second
phase. Module names and file slugs are slugs, such as `auth` or `user-store`.
`brief_create` and `claim_file` refuse any other name.

A name is unique within a run and is the address other agents use in the ledger.
The child's prompt starts with it: `You are <name>.` The child passes that name as
`caller` on every ledger call and never passes `agent_id`; a hook stamps the real id.

Each session also has a session name, which is unique on the machine:
`<repo slug>-r<run id>-<MMDDHHMM>-<name>`, and `<repo slug>-oracle-<MMDD-HHMMSS>` for the Oracle. `SendMessage`
addresses a session only by its session name. The ledger maps each session name to
its agent.

## Starting a child

1. The parent calls `brief_create` with the child's name, role, a model from that
   role's approved list, and the brief.
2. The parent calls `agent_spawn(caller=<its name>, child_name=<the child's name>)`.
   It checks the role, the model, and the brief, queues the start when a parallelism
   cap or free memory leaves no room, then starts the child's session with `claude --bg --agent swarm-<role>`
   and the prompt:

   ```
   You are <name>.
   Read your brief from the swarm ledger and follow it.
   ```

3. The parent ends its turn. The child's message wakes it.

## Wake-ups and next

`handoff_submit`, `return_work`, `message_post`, and `phase_update(handed_up)` leave
work for another agent. Each records that the caller owes that agent a wake-up and
returns a `next` field with the exact call to make:

- `SendMessage(to="<session name>", message="<one-line pointer>")` when the
  recipient's session is running.
- `agent_resume(...)` when it is not.

In a session whose hooks run through the sentinel-swarm mod, `next` says the mod wakes
the agent: the mod sends each owed wake-up itself with `$.session.send` to the target's
session id, after each ledger call and before the Stop hook runs, and marks it paid
only when the send is delivered. Otherwise the caller makes that call before it ends
its turn, and the `post_any` hook clears the debt when it sees the `SendMessage`. The
`stop` hook blocks a Manager, Lead, Coder, or Driver that still owes one, and names the
`SendMessage` or `agent_resume` call. The message only points at the ledger record, for example
"Handoff 1 for hello.py is waiting in the ledger." The detail lives in the ledger.

Agents say what they have for each other with `message_post`, not a `SendMessage` of their
own. The mod sends a model's `SendMessage` to a swarm session name to that session's id, and
a `SendMessage` that fails because several agents carry the name is sent again to
`"<name> [<ref>]"`, with the ref of the session on this machine.

## Typed messages and held wake-ups

`message_post(to_name, body, type, records)` takes a `type`: `blocked`, `question`, `done`,
or `change`. `records` names what the message is about: `run:<id>`, `handoff:<id>`,
`issue:<id>`, `draft:<id>`, `file:<id or path>`. The inbox returns each record's facts, such as a test
run's counts and never its output. `done` needs a record. The ledger refuses a second
unread message from one sender to one reader with the same type about the same records.

The ledger holds the wake-up for a `done` message, and for a handoff, while another child
of the reader works. It delivers every held wake-up as one when no child works, with the
reader's next immediate wake-up, or after 30 minutes. `blocked`, `question`, and `change`
wake at once. A held `next` says to call nothing.

## Staged drafts

A Coder whose file a reader must check before the write calls `draft_save(path, content)`
for a path of its claim and sends the `draft:<id>` record. The reader calls
`draft_get(draft_id, from_line, to_line)`. The Coder then calls `Write` on that path with
content `draft:<id>`, and the `pre_write` hook puts the draft's text in the call. It refuses
another agent's draft, another path, and a file that changed since the save.

## Start calls in the SessionStart hook

For a Manager, Lead, Coder, or Driver, the `session_start` hook makes the start calls
before the model's first turn. It binds the session with `brief_ack`, then hands the
results of `ledger_info`, `brief_get`, `guidelines_get`, and, for a Manager or Lead,
`run_status` to the session as context. On a resumed session it hands over the same
results without binding again. When `brief_ack` is refused, the context carries the
refusal, and the `pre_ledger` hook denies every ledger tool but `brief_ack`,
`brief_get`, and the other tools that take no identity until the child binds itself.
The brief the hook hands over counts as a read of the brief for `handoff_submit`. The
Oracle makes its own start calls, because they need the user's answers.

## The first tool call in every session

`ToolSearch(query="select:<the role's working set>")`, with every tool the role uses
most in one comma-separated `select:` list. Each role template's start names its list.
The ledger server can still be connecting when a session opens, and this call waits
until it connects. A tool a role calls only at the end of its work stays out of the
list: a Coder loads `score_record` and `handoff_submit`, and a Driver loads
`drive_done`, with a second `select:` just before the first call.

## Tool names

- Ledger tools: `mcp__swarm-ledger__<name>`, from the server `swarm-ledger`.
- codebase-kg tools: `mcp__codebase-kg__<name>`, from the server `codebase-kg`.

## Tool order by role

| Role | Order |
|---|---|
| Oracle | `ToolSearch` → `ledger_info` → `run_start` → `repo_check` → `repo_branch_create` or ask the user → `profile_set` → `guidelines_set` → `phase_add` per phase → `phase_update(unlocked)` → per phase: `brief_create` + `agent_spawn` → review: `status_tree`, `run_status`, `issue_list` → `tests_run(full)` → `phase_review` → `phase_update(approved)` → `plan_unlocked` → `directive_inbox` at safe points → `run_pause(reason)` when only the user can unblock the run → `report_build` → `run_finish` |
| Manager | start calls in the hook → `ToolSearch` → `message_inbox` → `module_add` per module (the first one sets the phase to `working`) → per Lead: `brief_create` + `agent_spawn` → review the Lead reports → `module_review` (`tests_run(phase)` only when it refuses for a test run) → `agent_release` the Lead → `tests_run(phase)` → `phase_update(handed_up)` (a Manager sets only its own phase, to `working` or `handed_up`) → `message_post` to the Oracle → the `SendMessage` that `next` names |
| Lead | start calls in the hook → `ToolSearch` → `message_inbox` → per file: `claim_file` then `brief_create` then `agent_spawn` → on a handoff: `handoff_diff` then `score_record(kind="lead")` then `review_compare` then `approve` / `return_work` / `accept_incomplete` → after a return: `score_record(lead)`, `review_compare`, `attempt_record`, decide → `tests_run(module)` for the `tests_owed` only → `message_post` to the Manager → the `SendMessage` that `next` names |
| Coder | start calls in the hook → `ToolSearch` → `kg_search` → write the test file → write the source file → `tests_run(scope="file")` until green → `graph_upsert` → `ToolSearch` for `score_record` and `handoff_submit` → `score_record(kind="self")` → `handoff_submit` → the `SendMessage` that `next` names |
| Driver | start calls in the hook → `ToolSearch` → build → boot the device → `map-test` → `map-explore` → `drive_issue` per finding → `drive_checkin` every 30 minutes → `ToolSearch` for `drive_done` → `drive_done` → the `SendMessage` that `next` names |

Every role calls `message_inbox` at the start of each turn after a wake-up or a resume,
and again while its `remaining` is above 0. A wake-up that the mod delivers already carries the
unread messages, marked read, after `message_inbox() returned:`; the role then calls
`message_inbox` only when that text says more wait. A Manager's, Lead's, Coder's, or Driver's
Stop hook blocks once while it has unread mail.

`run_start` on a paused run resumes it: the run goes back to active. A paused run
keeps every gate.

## The gates the ledger enforces

- Nothing works for a child before `brief_ack`: the `pre_ledger` hook denies a
  registered child every ledger tool but `brief_ack` and the tools that take no
  identity.
- `agent_spawn` refuses a child without an unacknowledged brief from the caller and a
  session name a live session already uses. A start past the parallelism cap is
  queued, not refused.
- `brief_create` refuses a model that is not on the child role's approved list, and
  refuses a name a live agent already holds. A Manager brief needs an unlocked phase of
  the run; a Lead brief a module of the Manager's own phase; a Coder brief a file the
  Lead's module claimed for that name.
- `phase_update(unlocked)` refuses while a phase it depends on is not approved.
- `claim_file(..., depends_on=...)` and `module_add(..., depends_on=...)` record what a
  file or module uses. A dependent's brief is refused until each dependency's latest
  brief has a `contract`; `brief_get` returns them as `depends_on_contracts`.
- `message_post` reaches only the caller's parent, children, and siblings, in at most 2,000 characters.
  `SendMessage` reaches those, and any session the caller owes a wake-up.
- While the run has an open Driver finding, `brief_create` refuses an Oracle brief
  without `finding_ids`: the ids it fixes, or `[]` for none. It refuses an unknown
  finding id from any role. A child's brief inherits its parent's list.
- `wait_for(path, reason)` records that a Coder or Lead waits on a file that is not
  approved yet; the Lead that approves it owes the waiter a wake-up. A file already
  approved answers `waiting: false`.
- `claim_file` refuses a path that already has a live claim. The claim is the file
  lock; `who_owns(path)` names the owner.
- `accept_incomplete` refuses an empty reason, a handoff without `review_compare`, and
  work that neither the handoff nor an open issue reports as incomplete.
- `deferral_propose(body, kind, ...)` names what changes, and `kind` sets who decides:
  `file` or `module` the Lead, `cross_module` or `phase` the Manager, `plan` or `prd`
  the Oracle, `prd` only with a `user_chat` directive. With `parties`, it is a dispute,
  and only the closest shared ancestor of the parties decides it.
- `score_record(kind="lead")` must come before `review_compare`. After
  `review_compare` runs for a handoff, blind scoring is closed.
- `approve` refuses without a comparison, with a lead review that does not pass,
  while the file has an open issue, while a change request on the file is not yet
  verified, or while a departure on the handoff is open or pushed back.
  `return_work` refuses while a departure on the handoff is open.
- `module_review(accepted)` refuses while a departure in the module waits on the
  Lead or the Manager, or is pushed back and not yet reworked. `phase_review(accepted)`
  and `run_finish` refuse while a departure in their scope is neither signed off nor
  reworked.
- `tests_run` scopes are role-bound: file to the Coder, module to the Lead, phase to
  the Manager, full to the Oracle.
- `tests_run` starts the suite in its own process under the ledger server, bounded by
  `test_timeout_s`. It returns the result when the run ends within about 20 seconds,
  else `state: "running"` with the `test_run_id`; end the turn, and a wake-up names the
  result once it is recorded. A run counts as clean only with every skip named in
  `allowed_skips`, and a full run whose working tree changed counts for nothing.
- `override_grant` is the Oracle's alone.
- `agent_spawn` refuses to start a Manager until the run has a recorded `repo_check`.
  It does not require `obvious_start`; a not-obvious start is the Oracle's call to
  make, not a block.
- `phase_update(handed_up)` refuses unless every module of the phase has an accepted
  `module_review` newer than its last change. `phase_update(approved)` refuses
  without an accepted `phase_review` of the phase recorded since it was handed up.

## What handoff_submit refuses

`handoff_submit` is the hard check for a Coder. It refuses when:

- The tests fail, are missing, or are skipped. A file claimed with no `test_path`,
  such as an empty `__init__.py` or a config file, runs no tests; `phase_review` later
  refuses any such file that the code graph maps with functions or classes, unless the
  claim names a `no_test_reason` or the file no longer exists.
- The code graph is not current for the file: no node, an anchor that does not
  resolve, or a symbol in the file that no node maps.
- The self review is missing or older than the last edit.
- The Coder has an `accepted` change request on the file that is not yet
  `completed`.
- The work came back, and the Coder has not called `brief_get` for its own brief since.

On success it records the test run, saves a version of the file and the test file,
and marks the file handed up.

## The cycle

Every parent-and-child pair repeats: brief, work, self-review, hand up, review, then
approve, return, or accept as incomplete. A returned result counts as one fix
attempt. An improving attempt does not. The child stays available until its parent
approves its work, and release stops its session.

## Ownership

Every unit of work, a run, a phase, a module, or a file, has exactly one owner. A
non-owner that needs a change asks the owner through `cr_open(path, body)` instead
of editing the work; the ledger routes it to the file's owner, or up the ownership
chain (Lead, Manager, Oracle) when the owner has ended. Only the Coder writes
project files.

## Change requests

| Tool | Caller | Effect |
|---|---|---|
| `cr_open(path, body)` | Any role | Opens a request against a path; refuses a path with no `files` row, and a caller who already owns it |
| `cr_accept(cr_id, accept, reason)` | The recipient | `open` to `accepted` or `declined`; a decline needs a non-empty reason |
| `cr_complete(cr_id, notes)` | The recipient, or its nearest live ancestor once the recipient has ended | `accepted` to `completed`; a Coder needs its own fresh passing `tests_run(scope="file")` for the path since acceptance, any other caller needs one by anyone or an approved handoff of the file |
| `cr_verify(cr_id, ok, notes)` | The requester, or its nearest live ancestor | `completed` to `verified`, or back to `accepted` with the notes |
| `cr_list(state=None)` | Any role | The caller's own change requests; the Oracle sees every one in the run |

`handoff_submit` refuses while the Coder has an `accepted` change request on its
file that is not `completed`. `approve`, `phase_update(approved)`, and `run_finish`
each refuse while a change request on their scope's files is `open`, `accepted`, or
`completed`. `phase_update(handed_up)` refuses while one is `accepted`. Releasing an agent
hands its `open` and `accepted` requests to its nearest live ancestor, who gets a message.

## Departures and shortfalls

A departure records a break from the guidelines; `handoff_submit`'s `departures`
list writes one row per string, linked to the handoff, in state `open`. A newer
`handoff_submit` for the same file supersedes the earlier `submitted` handoff and closes
its `open` departures as `superseded`; record again, in the new handoff, each one that
still applies.
`departure_record(body, file_id=None, guideline_id=None)` records one outside a
handoff: a Coder for its own file, a Lead, Manager, or Oracle for work in its scope.

A departure passes up a chain for sign-off: the Lead, then the Manager, then the
Oracle. `departure_decide(departure_id, decision, reason, solution=None)` takes
`decision="agree"` or `decision="push_back"`, and only the next level may call it:

| State | Waits on | `agree` moves it to |
|---|---|---|
| `open` | The file's Lead, or the recorder's parent for a Lead's or a Manager's own departure | `lead_agreed`, or the next state up |
| `lead_agreed` | The phase's Manager | `manager_agreed` |
| `manager_agreed` | The Oracle | `signed_off` |

Every decision needs a reason, and `departure_decisions` keeps each one. A pushback
needs a suggested solution and sets the state to `pushed_back`:

- From the Lead, it is a return: the Lead calls `return_work`.
- From the Manager or the Oracle, the ledger resumes the chain below the decider. It
  reopens the file for the same Coder, un-releases the agents below the decider,
  records a fix attempt, posts the departure, the decider, the reason, and the
  solution to each of them, sets the module back to `returned` and a handed-up phase
  back to `working`, and owes a wake-up from each level to the next, down to the
  Coder. The result's `next` is the decider's wake-up.

The approval of the reworked file's next handoff marks the departure `reworked`.

A shortfall records a solution that works but that nobody found better.
`shortfall_record(body, file_id=None)` is any role, state `recorded`, and needs no
decision.

## Rubric dimensions and criterion keys

`score_record` takes `ratings = [{"dimension", "criterion", "value" 1..10, "reason",
"ref"}]` and `applicable = {dimension: null | "reason not applicable"}`. A dimension
marked applicable needs a rating for every one of its criteria. A rating below 9
needs a reason. A rating of 4 or lower opens an issue.

| Dimension key | Criterion keys |
|---|---|
| `meets_the_brief` | `does_what_was_asked`, `nothing_extra` |
| `testing` | `happy_path`, `edge_cases`, `proves_the_brief`, `no_empty_or_skipped` |
| `error_handling` | `api_and_io_errors`, `specific_and_catch_all`, `failures_reported` |
| `security` | `input_validation`, `injection`, `secrets`, `authn_and_authz`, `unsafe_defaults`, `new_dependencies` |
| `architecture` | `patterns_followed`, `guidelines_followed`, `contracts_honored`, `right_file`, `departures_recorded` |
| `code_structure` | `single_responsibility`, `modular`, `reusable`, `no_duplication` |
| `performance` | `no_needless_work`, `complexity_fits_data_size`, `sensible_resource_use` |
| `maintainability` | `clear_names`, `small_units`, `minimal_comments` |
| `accessibility` | `ui_files_only`, `accessibility_tools_check` |

A dimension score is the average of its criterion ratings times 10, from 10 to 100.
The target is 90, the floor is 70, and the criterion floor is 5. A file passes when
every applicable dimension is at or above the target and no criterion is below the
criterion floor. Mark accessibility not applicable on a file that is not UI.

## Escalation

An issue gets 3 rounds of up to 3 non-improving attempts each: round 1 is the Coder
and its Lead, round 2 brings in the Manager, round 3 brings in the Oracle. After
round 3 the Oracle changes the plan or notifies the user. `attempt_record` classifies
each attempt as improved, plateau, or regression, and restores the previous version
on a regression.

## Records

`.sentinel-swarm/` at the root of the main checkout holds `ledger.db`, `versions/`,
`report.md`, `server.json` (the ledger server's URL), and `hook.py` (the hook shim). It is excluded through `.git/info/exclude`, not the host repo's
`.gitignore`.

## Finding code

Every role queries the codebase-kg code graph first. Grep and Glob are the fallback
for when the graph does not have the answer or returns the wrong thing. The ledger
records each Grep and Glob a role runs as a graph gap, and the report lists them. The
Coder, the Lead, and the Oracle write to the graph, and only through the ledger's
`graph_upsert`: a Coder for nodes on its own file, plus anchors on its file added to a
node that spans files; a Lead for nodes that span files of its module or files no
module claims; the Oracle for nodes on files no module claims. A node description holds
at most 240 characters, codebase-kg's cap, and `graph_upsert` refuses a longer one.

No role commits or pushes. The ledger's shell gate refuses both, and the ledger commits
an approved phase itself. codebase-kg's own gates run in every role session: its search
gate denies a search of mapped code until a graph query has run, and its push gate
denies a `git push` while a mapped file is stale. A role never runs
`/codebase-kg:refresh` and never retries a push with `SKIP_KG` or `KG_STALE_ACK`; it
brings its nodes up to date with `graph_upsert`, and the user pushes.

No role answers an MCP elicitation. When an MCP server's tool asks the user a question
in a role session, sentinel-swarm declines it, and the tool returns what its server
makes of a decline. Ask through the ledger instead: `message_post` to your parent, or
`user_ask(question)` for the Oracle.

## Steering a live run from an ordinary session

An ordinary session has no ledger tools. To pass the user's instruction to a live
run's Oracle, run this from the host repo root:

```bash
python="$(command -v py >/dev/null 2>&1 && echo 'py -3' || { command -v python3 >/dev/null 2>&1 && echo python3; } || echo python)"
$python -I -S "${CLAUDE_PLUGIN_ROOT}/mcp/launch/ledger.py" directive --source outside_session --sender "<name>" "<text>"
```

The Oracle applies it at its next safe point. `--reply-to <directive id>` answers a
question the Oracle asked. The same command with `--status` and no text prints each
recent directive with its state: `unread`, `seen`, `queued` with the Oracle's note, or
`resolved` with its outcome.

## Source of truth

The design lives in `knowledge/prd/` in the sentinel-swarm repository.
