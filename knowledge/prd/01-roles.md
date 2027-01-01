# Principles and roles

## Principles for every role

1. **Exclusive ownership.** Every unit of work has exactly one owner: a run, a phase, a
   module, or a file. Nobody else changes it.
2. **Non-owners request, owners change.** An agent that needs a change in work it does
   not own files a change request. The owner makes the change. The requester verifies
   it.
3. **Planning prevents conflicts.** Each layer plans its breakdown so that two owners
   rarely need the same file. Change requests are the fallback.
4. **Every layer reviews.** No layer is skipped, even for a single hello-world file.
5. **Evidence, not claims.** A role reports work as complete only with recorded
   evidence: test runs, scores, and reviews. A later reader can confirm it from the
   records alone.
6. **Small scope, visible work.** A Coder holds one file. Each agent's context stays
   focused, and each agent's work is easy to see.
7. **No state lives only in an agent.** Every plan, brief, review,
   score, and decision is a ledger record, so a replacement agent or a later run can
   continue from the records.
8. **Only the Coder writes project files.** Every other role works through the ledger.
9. **No telephone game.** Every plan and task is a ledger record. A spawn prompt
   carries only the child's name. A wake-up message only points at a record. An agent
   re-reads its brief from the ledger before each handoff and after each return,
   instead of trusting its memory.
10. **Enforcement lives in hooks and ledger gates, not in prompt text.** A prompt says
    what a role must not do. A hook or a ledger gate stops it. Enforcement is a hard
    block, and only the Oracle overrides a rule.

## Roles

### Hierarchy

| Role | Count | Owns | Started by | Reports to | Agent file | Color |
|---|---|---|---|---|---|---|
| Oracle | 1 per run | The run and the PRD | The user, through the launcher | The user | `swarm-oracle` | cyan |
| Manager | 1 per phase | One phase | Oracle | Oracle | `swarm-manager` | green |
| Lead | 1 per module | One module | Manager | Manager | `swarm-lead` | purple |
| Coder | 1 per file | One file and its unit test file | Lead | Lead | `swarm-coder` | orange |
| Driver | 1 per exploration | One exploration: building, exploring, and its findings | Oracle | Oracle | `swarm-driver` | yellow |

- The minimum run is one of each of the first four roles. The Driver exists only when
  the host has cartographer and a driver plugin installed; `setup` writes
  `swarm-driver.md` only then. See "Driver" below.
- Each role starts only the role below it. The Oracle starts Managers and, through
  `drive_request`, Drivers; a Manager starts Leads; a Lead starts Coders. A Coder and a
  Driver start no ledger child.
- No role has the `Agent` or `Workflow` tool except the Driver, whose `Agent` tool runs
  only cartographer's own `map-driver` and `map-reviewer` subagents. The `pre_agent`
  hook denies an `Agent` call from every other swarm session, and denies any other
  `subagent_type` from a Driver session too.
  `mcp/tests/test_plugin_surface.py` checks the template surface for every role.
- A Lead reviews its Coders' work itself.
- No role template sets `maxTurns`. The watchdog and the escalation budget are the only
  controls on a runaway agent.

### Names

| Role | Name pattern | Example |
|---|---|---|
| Oracle | `oracle` | `oracle` |
| Manager | `mgr-<phase name>` | `mgr-p2-api` |
| Lead | `lead-p<phase ordinal>-<module name>` | `lead-p2-auth` |
| Coder | `coder-p<phase ordinal>-<module name>-<file slug>` | `coder-p2-auth-login` |
| Driver | `driver-e<exploration number>` | `driver-e2` |

- A phase name is `p<ordinal>-<slug>`. `phase_add` adds the `p<ordinal>-` prefix when
  the name lacks it, so `phase_add("api")` stores `p2-api` as the second phase. Module
  names and file slugs match `[a-z0-9]+(-[a-z0-9]+)*`; `phase_add` and `module_add`
  refuse any other name.
- `brief_create` refuses a Manager, Lead, or Coder name that does not match the pattern
  built from its phase and module rows, and names the expected form. `claim_file`
  applies the Coder pattern to `for_name`.
- `drive_request` sets the Driver's name from the exploration's ordinal in the run.

- A name is unique among the live agents of a run. It is the address in the ledger, and
  the agent passes it as `caller` on every ledger call.
- A session name is unique on the machine and is the address for `SendMessage`. A
  child's session name is `<repo slug>-r<run_id>-<MMDDHHMM>-<name>`, with the run's UTC
  start time, because a stale session keeps its old name and a rebuilt host restarts at
  run 1. The Oracle's session name is
  `<repo slug>-oracle-<MMDD-HHMMSS>`, from its launch time.

### Models

| Role | Default model (agent file `model`) | Approved list (settings `models`) |
|---|---|---|
| Oracle | opus | opus |
| Manager | opus | opus |
| Lead | sonnet | sonnet |
| Coder | haiku | haiku |
| Driver | sonnet | sonnet |

- The settings file holds the approved models per role (`models.<role>`). Choosing a
  model is automatic by default: each parent picks its child's model from the child
  role's list by how hard the task is, and `brief_create` refuses a model outside the
  list.
- A model the user names wins over the automatic choice, on or off the list:
  - **The Oracle:** `ledger.py launch --model <name>` (and `/sentinel-swarm:run`, which
    passes it). The launcher writes the name to `.sentinel-swarm/oracle-model`, so
    `run_start` records it and the watchdog resumes the Oracle on it, and the next
    launch without `--model` clears it: it is a one-time override. Without it, the
    Oracle starts on its role file's `model`, or on the first entry of `models.oracle`
    when the file has none. The launcher prints the model the Oracle starts on and why.
    When the role file's model is not the first entry of `models.oracle` and you named no
    model, it also prints one warning to stderr that names both, says the role file wins,
    and gives the two ways out: `--model <name>` for one launch, or an edit to the role
    file. The model does not change.
  - **Any other role:** the user names it in the PRD or a directive. The Oracle passes it
    with `brief_create(..., user_named=true)` and writes it into the brief, so a Manager
    and a Lead pass it on the same way. The brief records `model_named_by_user`. The flag
    is the agent's claim, so the ledger checks it: an off-list model needs the name, as a
    whole word in any case, in the run's PRD or in a `user_chat`, `outside_session`, or
    `skill` directive of the run; otherwise `brief_create` refuses.
  - Every model name, from `--model` or a brief, matches
    `[A-Za-z0-9][A-Za-z0-9._:[]-]*` (80 characters at most), so it can never pass as a
    flag to `claude`.
  - A named model off the role's list runs, with a warning, launch's on stderr or
    `brief_create`'s in its result, that says to add it to `models.<role>` to approve it
    for future runs. The parent passes the warning up to the user.
- `agent_spawn` passes the brief's model with `--model`.
- **(needs implementation)** Every role, the Oracle included, can run on a local model
  when the user picks it. The defaults stay Claude models. When the local endpoint or
  model is unavailable, the start fails and says how to set it up; no role falls back to a
  Claude model. See [18-local-models.md](18-local-models.md).
- Each role ships with one model selected. `brief_create(model="default")` records the
  role file's `model` when it is selected, and else the first selected model. A parent
  picks another only when the user selected more than one and the task is hard.
  Work reaches a Coder broken down
  far enough to run on Haiku.
- Escalation can raise the model: a fresh Coder in round 2 or 3 can run on the stronger
  model in its list. It can also raise the effort: `brief_create(effort=...)`
  sets the child's `--effort` above the role's setting.
- Unless the settings file says otherwise, the Lead and the Coder run at `low` effort,
  to hold down their cost, and every other role at `medium`. An explicit level keeps a run from following each user's own
  `modelSettings`. The registry records each agent's effort. The Lead, Coder, and Driver
  levels are starting points for an effort sweep on the benchmark.
- `drive_request` picks the Driver's model itself, from the first entry of its approved
  list, since the Oracle's call carries no `model` argument.
- The registry records the model of each agent. For the Oracle's row,
  `run_start` records the model the launcher uses, by the same rule. A new Oracle
  session that resumes the run records it the same way.

### Oracle

- **Does:** reads the PRD and asks the user about it. Checks the repo and creates the
  run's branch. Sets the test, build, and lint commands and the high-level guidelines.
  Plans the work as a dependency graph of phases. Starts one Manager per unlocked phase.
  Audits the scores and reviews from the layers below and investigates the low ones.
  Runs the full test suite after each phase hands up. Reviews and approves each phase.
  Decides departures at its level. Resolves directives. Arms the watchdog listener.
  Grants overrides. Decides between a notification now and a line in the final report.
  Requests each Driver exploration and starts fixes from its findings. Writes the final
  report and finishes the run.
- **Owns:** PRD meaning, acceptance criteria, the guidelines, the phase plan, the final
  verdict, and all communication with the user.
- **Arbitrates:** disputes between Managers, including which Manager owns a shared
  file, and any dispute whose parties share no ancestor below it. A dispute is a
  `deferral_propose` with `parties`; only the closest shared ancestor of the parties
  decides it. See "Disputes" in [04-agreements.md](04-agreements.md).
- **On a low score or a failed full run:** returns the work to its Manager, opens a new
  phase, or accepts the result with a recorded reason.
- **Escalates to the user:** only an issue that research and rework cannot solve.
- **Must not:** write a project file, start a subagent, score a file, direct a Lead or a
  Coder, or report a test result from its own reading. `message_post` reaches only its
  Managers and the Driver.
- **Done when:** every phase is approved, the full suite passes, the evidence is on
  file, and `run_finish` accepts the run.
- **Tools:** Read, Grep, Glob, AskUserQuestion (in an interactive session only;
  `pre_ask` denies it in a background session), ToolSearch, WebSearch, WebFetch,
  SendMessage, the task list tools (`TaskCreate`, `TaskUpdate`, `TaskList`, `TaskGet`), Monitor (the watchdog call only), PushNotification (the notifications
  the ledger records for the user), its ledger tools, `user_ask` among them, and the
  codebase-kg read tools. No write tool and no shell. Of the graph write tools, it holds
  only `graph_upsert`, for nodes whose anchors lie on files no module claims.
- **Asks the user:** in a background run, with `user_ask(question)`, which posts an
  open `needs_user` directive and notifies the user, and keeps every part of the run
  that does not need the answer moving.

### Manager

- **Does:** breaks its phase into modules (`module_add`). Starts one Lead per module.
  Agrees with other Managers on one owner for any shared file before a Lead claims it.
  Reviews each Lead's result: whether the Lead met its tasks, and the files whose self
  and Lead scores disagreed. Runs a phase-scope test on a module only when
  `module_review` refuses for one, and on each of the phase's test files before the
  hand-up, as the cross-module check. Decides
  departures at its level. Records `module_review`, releases each accepted Lead, and
  hands the phase up to the Oracle.
- **Owns:** the phase, its module breakdown, the boundaries between its Leads, and test
  health across its modules.
- **Arbitrates:** disputes between its Leads, and the contracts between its modules,
  through the dispute record in [04-agreements.md](04-agreements.md).
- **On a regression:** starts a new Lead to fix it.
- **Must not:** write a project file, score a file, or direct a Coder without going
  through the Coder's Lead. `message_post` refuses a Coder, and `pre_send_message`
  refuses a `SendMessage` to one unless the ledger owes it a wake-up from the Manager.
- **Done when:** the Oracle approves the phase.
- **Tools:** Read, Grep, Glob, Bash and PowerShell (limited to the named host commands
  in the settings' `commands` list), ToolSearch, SendMessage, the task list tools, WebSearch, WebFetch, its
  ledger tools, and the codebase-kg read tools. Its `claim_file` claims a path no module
  owns into one of its modules.

### Lead

- **Does:** breaks its module into per-file tasks. A task is a pair: the source file and
  its unit test file, owned by one Coder. Claims each file, briefs one Coder per file,
  and starts it. Scores each handoff blind, compares, and approves, returns, or accepts
  it as incomplete. Classifies each fix attempt. Decides departures first. Runs the
  module's tests when every file is settled, and reports to its Manager. Writes the
  graph nodes that anchor on several files with `graph_upsert`, when each file is one of
  its module's or one no module claims.
- **Owns:** the module, the file assignments inside it, the contracts between its files,
  and the approval of each Coder's work.
- **Arbitrates:** disputes between its Coders about contracts and about where a shared
  function belongs, through the dispute record in [04-agreements.md](04-agreements.md).
- **Must not:** write a project file, or read a Coder's scores before it records its
  own.
- **Done when:** its Manager accepts the module with `module_review` and releases it.
- **Tools:** the same as the Manager, without the shell. Of the graph write tools, it
  holds only `graph_upsert`, for nodes that span two or more files, each its module's or
  unclaimed.

### Coder

- **Does:** searches the code graph for existing code before it writes. Writes the test
  file first when it can, then the source file. Test-first is the expected practice,
  not a gate. Runs its tests through `tests_run` until they pass. Updates the code graph
  for its file with `graph_upsert`, and adds anchors on its file to a node that spans
  files. Scores its own work with `score_record(kind="self")`
  and fixes what the score shows; that fix is not an escalation attempt. The template
  sets no review loop of its own: the self score, the `tests_run` gate, and the Lead's
  blind review are the checks. Hands off. Works with its Lead and other Coders on contracts, through the ledger.
- **Owns:** one file and its unit test file. "File" means any project file the run
  touches: new or existing, code or configuration.
- **Tests cover:** the happy path, the known possible edge cases such as API errors,
  and error handling that catches the specific error types plus a catch-all.
- **Must not:** edit a file it does not own. It files a change request instead.
- **Done when:** its Lead approves the file or accepts it as incomplete.
- **Tools:** Read, Grep, Glob, Write, Edit, Bash and PowerShell (gated), ToolSearch,
  SendMessage, the task list tools, WebSearch, WebFetch, its ledger tools, and the codebase-kg read tools. It
  changes the graph only through `graph_upsert`.

### Driver

- **Exists only when:** the host has `cartographer@cartographer` active (enabled and
  installed, see "Plugin detection" in [11-setup-and-settings.md](11-setup-and-settings.md))
  and at least one of `android-driver@accessibility-tools`, `ios-driver@accessibility-tools`, or
  `web-driver@accessibility-tools`. `setup` writes `swarm-driver.md` only then;
  `drive_request` refuses clearly when either is missing. When the plugins are
  missing, the run skips every exploration step, and the report needs no special entry
  for it. A Driver whose plugins are installed but fail to load is a normal blocking
  issue: the Driver, or the Oracle, calls `drive_unavailable(reason)`, which files a
  directive for the Oracle. The Oracle tries to resolve the cause. Explorations resume
  once it is fixed, and the run skips them only when the user decides to go without the
  Driver. The report shows it only as its directive and its notification. See
  "Explorations" in [02-run-lifecycle.md](02-run-lifecycle.md).
- **Started by:** the Oracle only. Only the Oracle sends requests, with
  `drive_request`. The Driver starts when the request arrives, and it shuts down when
  its exploration ends. Each session is named `driver-e<exploration number>` after the
  session-name prefix above, for example `myapp-r1-09251430-driver-e2`.
- **Does:** builds the app with `build_command` and `build_command_by_path`, boots the device, replays recorded
  routes with cartographer's `map-test`, then explores toward the Oracle's focus list
  with `map-explore` through cartographer's own `map-driver` and `map-reviewer`
  subagents. The `pre_skill` hook holds that order: it denies `map-explore` until
  `map-test` has run in the open exploration. Records each finding with `drive_issue` as it is found, checks in with
  `drive_checkin` every 30 minutes, shuts the device down, and ends the exploration
  with `drive_done`, which owes the Oracle a wake-up. The ledger releases and stops the
  Driver's session once that wake-up is sent. When a failed build or a
  device that will not boot stops it, it records a finding and passes `blocked` to
  `drive_done`, which notifies the user.
- **Tests the app:** the Driver explores, tests, and records findings. Every other role
  does unit testing only, because the app cannot build while other edits are in
  progress.
- **Devices:** it boots the emulator, Simulator, or browser at the start of each
  exploration and shuts it down when the exploration ends, so no device holds memory
  between explorations.
- **Platforms:** Android first, then web, then iOS once a Mac is available.
- **Works through cartographer:** it does not drive the device itself. cartographer's
  `map-explore` and `map-test` do, and cartographer records each run and its evidence in
  `knowledge/cartographer/runs/<run-id>/`. The Driver turns cartographer's findings into
  ledger findings for the Oracle.
- **Subagents:** it is the one role allowed subagents, and only cartographer's own:
  `map-driver` and `map-reviewer`. The Oracle does not run them, so its context stays
  small. A subagent's Write, shell, and Skill calls are gated as the Driver's: it writes
  no project file, runs only the build commands, and calls `map-test` before `map-explore`.
- **Owns:** one exploration: the build, the device session, and every finding it
  records, with evidence in cartographer's run folder.
- **Must not:** write or edit a project file. It has no Write or Edit tool. It must not
  fix anything; it observes and reports, and the Oracle turns its findings into a fix
  wave.
- **Done when:** it calls `drive_done` and sends the wake-up its `next` names.
- **Tools:** Read, Grep, Glob, ToolSearch, SendMessage, the task list tools, Bash and PowerShell (gated to
  `build_command`), Agent (gated to cartographer's `map-driver` and `map-reviewer`
  subagents only), Skill, its ledger tools, and the codebase-kg read tools. No
  Write or Edit. cartographer's MCP server and the installed driver plugins' servers
  join its session only, the same way the a11y servers join every role's: see
  [09-mcp-servers-and-code-graph.md](09-mcp-servers-and-code-graph.md).

See "Explorations" in [02-run-lifecycle.md](02-run-lifecycle.md) for the request queue,
the finding shape, the stop rules, and the loop between exploration and fix waves.
