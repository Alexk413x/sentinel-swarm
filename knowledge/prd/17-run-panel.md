# Run panel

The run panel is a side pane that shows a swarm run as a tree of agents and the work
each one owns, with what waits on the user at the top. It reads the ledger. It writes
to the ledger only when the user answers in the panel: an answer to the Oracle's
question goes in as a directive reply, and an Allow or Deny answers a held permission
request.

## Opening it

- The plugin's mod registers two function tools, both deferred, in every session that is
  not a swarm role session. No role's `tools` allowlist names them, so a role could not
  call them, and each registration of a tool the session cannot see takes 8 s:
  - `open_panel` (`mcp__sentinel-swarm__open_panel`) opens the pane. `repo` names the
    host repo; without it the pane keeps the repo it already reads, or the session
    folder. It opens in any folder, with or without a ledger or a live server.
  - `swarm_status` (`mcp__sentinel-swarm__swarm_status`) answers
    `{"running": boolean, "repo": string, "tasks": {"open": number, "done": number} | null,
    "agents": [{"session_id": string, "name": string, "role": string, "run_id": number,
    "ended": boolean}]}`. `running` is true while the repo's ledger server answers
    `GET /health` with its own name and that repo. It reads `.sentinel-swarm/server.json`
    and makes one localhost request for the health check.
    - With no active run, `tasks` is `null` and `agents` is empty, and the tool makes
      no other request.
    - While a run is active, the tool reads the same snapshot as the pane, over
      `GET /panel` with the launcher as the fallback, and summarizes the runs whose
      `ended_at` is `null`. `agents` holds every agent of those runs, found by walking
      `children`: `session_id` is the agent's `agent_id`, so it names the agent's folder
      under `~/.claude/tasks`, and `ended` is `ended_at !== null`. A queued agent has no
      session yet and is left out.
    - `tasks` counts the task ids of those agents' `task` and `tasks`, each id once even
      when several agents list it. `done` counts those whose `status` is `done`, and
      `open` counts the rest. The Oracle's own task, `run:<id>` (all phases), is the
      whole run, not a ledger item, and no count includes it.
    - When the snapshot cannot be read while the server answers, the tool reports
      `running: true`, `tasks: null`, and `agents: []`.
- The mod also registers `swarm_control` (`mcp__sentinel-swarm__swarm_control`); see
  "Asking an agent to halt the run" in
  [11-setup-and-settings.md](11-setup-and-settings.md).
- Another plugin may call `open_panel` and `swarm_status`. The-index shows a swarm button on its band
  whenever `swarm_status` is listed: orange with no active run, green while
  `swarm_status` reports one, with the open task count after it. The button calls
  `open_panel`. Its Task List pane groups the task lists of the swarm's agents by run,
  using `agents`.
- The mod never opens the pane on its own, so swarm role sessions never draw it.

## The swarm row

In a repo that has `.sentinel-swarm/hook.py`, the mod draws one row above the prompt.

- `⌬ SWARM` opens the pane. It is green while the run is active and orange otherwise.
- Three totals for the live run follow it, each hidden at zero: the agents working or
  testing (`3 agents`), their sessions' background tasks in the `suggestion` colour
  (`2 bg`), and the open ledger tasks (`14 tasks left`).
- While the panel's Waiting on you box for the run holds anything, the row ends with a red
  `⚠ needs you` button (`⚠ 2 need you` for two), after the pause and stop buttons. It opens
  the pane on the Run tab, so a closed pane does not hide a request. It does not count a
  wait that only `claude agents` reports, until the watchdog records it.
- When something new starts waiting, a session that is not a swarm role calls Claude Code's
  `PushNotification`, once per item across sessions (`$.store`). Claude Code delivers it to
  the desktop, and to the phone while Remote Control is connected, and skips it while the
  user is at the terminal. It needs an open session in the repo.
- The state word and buttons follow the newest run that has not ended:

| State | Row shows | Buttons |
|---|---|---|
| No such run | | none |
| Active | `running` | pause, stop |
| Paused | `paused` | resume, stop |
| Paused, with agents parked by a stop | `stopped` | resume |

- `stop` takes two presses within 5 seconds, because a focused band arms digit keys.
- The buttons run the same code as the commands, so they take no model turn.
- The row reads the panel snapshot, not the server's health: the server exits on a
  paused run. It reads at session start, after a button, command, or `swarm_control`
  call, every 15 seconds while the server answers, and once when it stops answering.
- The row uses `Box`, `Text`, and `Button` alone, so every surface that draws the band
  draws it.
- The-index draws its own `⌬ SWARM` segment until its swarm code is removed.

## What it reads

- While the pane is open, the mod refreshes it every 5 seconds. While the repo's
  ledger server runs, it reads the document over the server's `GET /panel` route; the
  request carries the bearer token and the `X-Sentinel-Swarm-Repo` header, as the hook
  route does (see "The panel route" in [06-ledger-server.md](06-ledger-server.md)).
  With no server, or when the route answers anything but a 200 for this repo, the mod
  runs `mcp/launch/ledger.py panel --repo <repo>` from the plugin folder on the base
  interpreter with `-I -S`. Both run `panel.py`, which reads the ledger read-only and
  Claude Code's session files for each session's state, and return one JSON document.
  The route and the launcher take the same inputs: `waiting` (a session id or name,
  repeatable), `detail` (an agent id), `brief` (a task id), and `todos` (`todos=1` on
  the route, `--todos` on the launcher).
- The document carries no brief body. Each task has `has_brief` (a brief or goal
  exists) and its one-sentence `summary`; `brief` is `null`, except on the one task the
  `brief` input names. This keeps a refresh small: every brief used to ride along, about
  240 KB for a run of 100 agents.
- The document lists every run, newest first. Each run carries its state, outcome,
  branch, elapsed time, agent counts, the agent tree (Oracle, Managers, Leads, Coders,
  and the Driver), and what waits on the user: the open `needs_user` directives, the
  watchdog's open `needs_user` and `run_stalled` findings, the open permission requests
  of its live agents that have not expired (`permissions`: the request id, the agent,
  the tool, the input summary, Claude Code's reason, and when it was asked and
  expires), and a paused run's reason (the reason of the run's latest move to `paused`).
- The Messages tab lists the newest 100 messages between agents and directives of each
  run, newest first, as `from → to`, the time, and the start of the text. An unread one is
  bold, and pressing a line opens up to 4,000 characters. The panel reads them only while
  the tab is open (`messages=1`, `--messages`).
- On the Help tab the busy and testing symbols move as they do in the tree.
- The panel lists directives and waiting questions newest first. "Your directives" shows the five
  newest, one line each, and pressing a line opens the Messages tab.
- Each run also carries `directives`: its open directives from `user_chat`,
  `outside_session`, and `skill`, plus the 5 newest of them that resolved, each with its
  state (`unread`, `seen`, `queued`, `needs_user`, or `resolved`), the time of that state,
  the Oracle's note or resolution, and the outcome. See "Your directives" below.
- Each agent carries its session id, session name, and transcript path. A child that
  `agent_spawn` queued in `spawn_queue` has a brief but no session yet; it sits in the
  tree under its parent as a queued row, with its brief's task and the queue's reason.
- When the snapshot has a live run, the mod also runs `claude agents --json` through
  `$.process`. A session whose `status` or `state` is `waiting` or `blocked`, or that
  carries `waitingFor`, is waiting on a person. A `blocked` session with no `waitingFor`
  shows as "is blocked on you". The mod matches it to a live agent by session
  id, or by session name when the id changed. For each match it reads the agent's
  transcript through `$.fs` and takes the last tool use that has no tool result: the
  tool and its input (a shell command, a file path, or the input as JSON, cut at 400
  characters), or an `AskUserQuestion`'s questions and option labels. A transcript over
  the 4 MiB `$.fs` limit, or one that does not read, leaves the request text out.
- Each refresh also makes the `swarm_status` check, so the pane knows whether a run is
  active.

## Halt buttons and tabs

While the pane's repo has a run that has not ended, the pane starts with the state and
buttons of the swarm row. They act on the repo the pane reads.

Below them, three tabs, shown with or without a run:

- **Run** — the view the sections below describe. Each run's section ends its tree of
  agents and phases with a **Tasks** group, closed at first, that holds each agent's
  Claude task list. A card shows the role, the name, and the in-progress, pending, and
  completed counts. It lists the tasks in id order and starts open when one is in
  progress. Cards with a task in progress come first.
- **Settings** — the models and effort of each role and the session cap; see "Changing
  settings from the panel" in [11-setup-and-settings.md](11-setup-and-settings.md).
- **Help** — a grey box lists every mark, one to a row: the agent marks, the work marks,
  and what sits beside an agent (the `(n)` count, the background task count, `✉`, `↯`,
  and `▾`/`▸`). Short sections with examples follow: reading the tree (with "dimmed:
  ended or not started"), answering (`Copy`, the `Read →` and `Fix →` buttons, the answer field,
  Allow and Deny and their deadline), halting a run (pause, stop with two presses,
  resume), and the `⚠ needs you` button and push notification.

When asked with `todos`, the snapshot carries each agent's list as `todos`, read from
`<config>/tasks/<session id>/*.json`, for runs that have not ended and for the newest run.
Without it, `todos` is `null` and no task list file is read. The mod asks only while a
run's Tasks group (a blank line above and below it) is open; the row and `swarm_status` never ask. Opening the group starts
a refresh, and the group says "Reading the task lists..." until the lists arrive, or shows
why the read failed. A shared list (`CLAUDE_CODE_TASK_LIST_ID`) is not read.

## With no active run

- When the repo's ledger server does not answer, a box above the runs says how to
  start one:
  - No ledger: the repo has had no run. Prepare it with `/sentinel-swarm:setup`, then
    start a run with `/sentinel-swarm:run` and a PRD.
  - The newest run has not ended: it stopped before it finished. Continue it with
    `/sentinel-swarm:resume`, or start a new run.
  - Otherwise: start a run with `/sentinel-swarm:run` and a PRD.
- The repo's past runs follow in their sections, so the panel is also the run history.

## Waiting on you

- A **Waiting on you** box with a red border sits under the controls whenever a live
  run waits on the user. It lists:
  - every role session that `claude agents --json` shows waiting or blocked **and**
    whose transcript ends in a tool call with no result, as "waits on a permission
    prompt" or "waits for your answer". Claude Code also shows `waiting` or `blocked`
    for a session that ended its turn on a work blocker, and for an idle Oracle; with
    no pending request the session is not listed, the same rule as the watchdog's
    `needs_user` (see [08-watchdog.md](08-watchdog.md));
  - every held permission request, as "asks to run <tool> (permission request <id>)";
  - every open `needs_user` directive, as a question from the Oracle;
  - every open watchdog finding of kind `needs_user`, unless that agent's session wait
    or held request is already listed, and of kind `run_stalled`;
  - a paused run, with its reason.
- Each item is a red-bordered box (`borderColor="error"`) in the Waiting on you box,
  the one place to answer it. It names the agent, then the actual request: the tool and
  its input, or each question and its options, and where to answer. The agent's row
  carries one line, "⚠ <what it waits on> · answer it under Waiting on you".
- The pending request comes from the ledger, not from the mod: each refresh first reads
  `claude agents --json`, then runs `mcp/launch/ledger.py panel --repo <repo>
  --waiting=<session id> --waiting=<session name> ...` for the sessions it shows
  waiting or blocked. The ledger reads the last 256 KB of each matching live agent's
  transcript and returns the pending call as the agent's `request` (`null` with none).
  A mod reads only whole files of up to 4 MiB, which a long transcript passes. The
  refresh skips the listing while the last snapshot had no live agent.
  - A waiting session is answered in agent view (`claude agents`), on the session the
    box names. The panel cannot answer a prompt Claude Code already shows; it answers
    only the requests a role's own mod holds for it (below).
  - A held permission request shows the tool and its input summary, Claude Code's
    reason, and **Allow** and **Deny** buttons. A press runs `mcp/launch/ledger.py
    permission --repo <repo> --id <id> --allow` (or `--deny`), a toast says whether it
    went, and the panel refreshes. The box also says when the hold ends, after which
    the session shows Claude Code's own prompt in agent view. Every surface the mod API
    lists carries `Button`.
  - A box's header shows, dimmed at its right edge, the time the request was made.
  - Pressing a box's title collapses its description, and pressing it again opens it. The
    buttons and the answer field stay.
  - A `needs_user` directive's box can hand the directive to the chat. An `Agent:` row under a blank line holds
    `Read →`, which puts the same text, and `Fix →`, which puts
    `Read Directive #<id> and solve the issue there`. `Copy`, at the right of
    that row, puts the box's header (title, directive number and
    time) and the whole text on the clipboard. None of them sends it, so the user can add
    instructions; a draft already there is kept, with the text on a new line. A toast says
    to press Esc, because a mod cannot move the keyboard to the prompt box.
  - A `needs_user` directive's box has an answer field. A blank line is above it, its row has
    a darker background and starts with one `:`, and its only hint is the placeholder `Reply to Directive <id>...`. The field is one
    row, and three once the text passes 40 characters or holds a newline, so a long answer
    wraps and then scrolls inside it. The panel keeps the typed text
    as a draft in `$.state` (`panelAnswers`, keyed by the item), so a refresh redraws
    the field with it. Pressing the question's text moves the focus to the
    field (`$.ui.focus`), and the field asks for the focus when the pane takes the
    keyboard, so a person who clicks the question and types reaches the field. A
    refusal of the focus shows as an error line (below). Enter sends the text through `mcp/launch/ledger.py directive
    --source user_chat --sender "run panel" --reply-to <id>`, which resolves the
    directive and owes the Oracle a wake-up (see "Directives" in
    [04-agreements.md](04-agreements.md)), so an Oracle that stopped to wait for the
    answer starts a turn at its next self-wake poll, within 15 seconds. The box shows
    "Sending..." at once, then "Sent at <time>. The Oracle reads it at its next step."
    and clears the draft, or "Not sent: <reason>" and keeps the draft. An empty answer
    shows "Not sent: the answer is empty." A toast says the same. A surface with no `Input` element says to send
    the reply with the directive command from `/sentinel-swarm:run` instead.
- Every press, answer, and refresh has a visible result. A failure shows as a toast and
  as a red line under the controls, which stays until the next action; a failed
  read of the ledger shows its reason in the same place. No handler swallows an error.
- A stall or a pause belongs to no agent row, so the top box shows its detail and what
  to do: check the run with `/sentinel-swarm:status` and message the Oracle, or fix the
  cause and message the Oracle or run `/sentinel-swarm:resume`.
- The row of an agent with an item shows the warning glyph `⚠` and is never dimmed.

## Settings

- The instructions come first, then `Sessions at once` with `default` at its right end and a
  wide `-` and `+` around the number, then the roles.
- Every tab has a blank line under its header buttons.
- A dim rule separates the messages on the Messages tab.
- Each role's header row has `default` at its right end, which restores the shipped model
  and effort. A blank row separates the roles, and the choices have space around them.

## Your directives

- A live run's section ends with a **Your directives** list, one line for each of the five
  newest directives the document's `directives` carries, newest first:
  `#<id> <state> <time ago>[: <note>] · <first 40 characters of the text>`.
- The state is `unread` (the Oracle has not read it; shown in the warning colour),
  `seen` (the Oracle read it with `directive_inbox`), `queued` (the Oracle
  acknowledged it with `directive_ack` and the note says when it applies), `waits on your
  answer` (a `needs_user` outcome, with the question), or the outcome with the
  resolution as its note (`applied`, `scheduled`, `declined`, or `answered` for a reply).
  Resolved lines are dimmed.
- The list is read-only. A directive from the watchdog, the Driver, or the Oracle's
  `user_ask` is not listed.

### Answering a permission prompt in the panel

A role session holds a call Claude Code would ask the person about, and the panel
answers it. The hold is a mod hook, since the plugin has no command hooks.

- **Which calls.** The mod's `tool.check` hook runs in role sessions only, the sessions
  the gates act in. It first reads Claude Code's own verdict with `next(e)`. It holds the
  call only when all of these hold:
  - the verdict is `ask` and carries no `plugin`, so it is Claude Code's own ask, not
    another plugin's;
  - `e.approver` is `person`, so a person would answer the ask;
  - `e.tool_use_id` is set, so it decides a real call, not another plugin's
    `$.tool.check` query;
  - the tool is not `AskUserQuestion` or `ExitPlanMode`, which require the person: a
    hook's allow does not dismiss their dialog;
  - `permission_hold_seconds` is above 0, and the session's ledger server answers.
- **The hold.** The hook posts `permission_request` with the tool, its input, and Claude
  Code's reason. The ledger records an `open` row in `permission_requests` with a
  one-line summary of the input (the file path, command, path, or URL, or the input as
  JSON, cut at 300 characters) and `expires_at`, `permission_hold_seconds` from now.
  It answers the request id, the hold, and the long poll's wait (25 seconds). The hook
  then posts `permission_wait` in a loop. Each post returns once the request is
  answered, after 25 seconds, or at `expires_at`.
- **The answer.** `allowed` returns `{ decision: 'allow', reason: 'Allowed by the user in
  the run panel' }`. `denied` returns `{ decision: 'deny', reason: 'The user denied this
  in the run panel' }`, with the note after a colon when one was given. The ledger
  records `answered_at` and `answered_by` ("run panel").
- **The fallback.** At `expires_at`, after one more poll than the hold needs, on any
  error, or when the ledger records no request, the hook marks the request `expired`
  (best effort) and returns Claude Code's verdict unchanged. The session then shows
  Claude Code's own prompt, which the user answers in agent view. When the person
  interrupts, `next.signal` aborts, and the hook marks the request `withdrawn` and
  returns the verdict. Its `.catch` returns `next(e)`, Claude Code's verdict, so a
  failure falls back to the ask and never to an allow. The hook never changes an
  `allow` or a `deny`.
- **The hook's budget.** A mod hook's budget is 10 seconds of its own code
  (`HookBudget.ms`). The time it awaits `$.http.fetch` does not count, so the hold can
  last minutes. Past the budget its `.catch` runs with a 1-second grace (`catchMs`).
  After `next.signal` aborts, a hook has 5 seconds (`lingerMs`); the hook stops waiting
  on the poll at once.
- **The routes.** `permission_request`, `permission_wait`, and `permission_close` are
  hook events on the token-authenticated `POST /hook/<event>` route. Each answers
  nothing for a session that is not a live agent of the live run, and
  `permission_wait` and `permission_close` act only on the caller's own request.
  `permission_wait` runs on the server's request thread, never on a hook worker, so a
  held session does not hold up other sessions' gates. See "The hook route" in
  [06-ledger-server.md](06-ledger-server.md).
- **Answering.** `mcp/launch/ledger.py permission --repo <repo> --id <id> (--allow |
  --deny) [--note <text>]` answers an open request. It refuses a request that is not
  open. It marks an open request past `expires_at` `expired` and refuses it, saying to
  answer the prompt in agent view.
- **The watchdog.** While the hook holds a call, Claude Code shows the session busy.
  The watchdog reads open, unexpired requests and treats the session as waiting on the
  user: it files `needs_user` with the tool and input, which notifies the user and is
  reminded every `remind_minutes`, and it does not report the session `stuck` or
  `crashed` or count it as working for `run_stalled`. See [08-watchdog.md](08-watchdog.md).
- **Who can answer.** Only the `permission` launcher writes an `allowed` or `denied`
  answer. A role session's routes only expire or withdraw its own request, and a role's
  shell runs only its allowlisted commands, so no role tool answers a request. Code a
  role runs through its test command can write any file, the ledger included; that code
  can already do what the held call would, so the hold is no weaker than Claude Code's
  own prompt against it, and no stronger.

## The tree

- Each run sits in its own bordered section. Clicking the header line collapses or
  expands it. The newest run starts expanded.
- Each agent row shows a status glyph, its name in its role colour, its unread and owed
  counts, and its own task at the right end of the line. Its open card starts with the
  role, model, and effort, and shows a queued row's reason. A row has no hover text.
- After the title, in the `suggestion` theme colour, a row shows the number of
  background tasks the agent's session runs, and nothing for none (`lead-a (3) 2`). It
  is the document's `background`. See "The background task count" below.
- An agent with children or tasks shows its count after its name and a `▾`/`▸` before
  it; clicking the arrow collapses or expands it. The Oracle is not collapsible.
- The phases no Manager has started yet sit under one **phases not started (n)** row
  below the Oracle. Clicking it collapses or expands the list. It starts expanded with
  4 phases or fewer and collapsed with more; collapse all and expand all include it.
- Clicking an agent's name opens its **detail card** below the row, in a box with the
  role's colour; clicking the name again or **close** closes it. One card is open at a
  time. The card shows:
  - its role, model, and effort; its ledger state, session state, and session name;
    the model is the one that answered the agent's latest request, read from its transcript,
    never the one asked for, and reads **model pending** before the first reply;
    what it is doing and how long ago its last heartbeat was; the phase, module, or
    file it works on; unread messages and owed wake-ups; a park or end reason;
  - what it waits on, when it waits on the user, and its own task and state;
  - **Recent steps**: its last 8 main-thread steps, oldest first, each with its age:
    `›` a line it said, `▸` a tool call and its input, `✕` a tool error. The panel
    passes `--detail=<agent id>` to `ledger.py panel`, which reads them from the last
    256 KB of that agent's transcript as the agent's `recent`, on each refresh while
    the card is open, and right after the click;
  - how to talk to it: run `claude agents` and open its session. A mod can switch the
    main view only to the session's own agents (`$.ui.view`), not to another
    background session, so the card cannot open the swarm session itself.
    The mod API has no call that opens or attaches another session; the card is the
    detail view that stands in for it.
- Tree lines take the colour of the parent they come from. Oracle and Manager lines
  reach the bottom of their expanded sections.
- A row is dimmed when its agent has ended or has not started:
  - it has ended, or its state is `released` or `parked`;
  - the ledger parked it (`parked_at` set), for example while it waits for memory;
  - its session is gone;
  - its own task is `approved`;
  - it is a Manager whose phase is still `planned`;
  - it is a queued child with no session yet.
  A row that works keeps full colour, and so does a row that waits on the user or shows
  the testing mark.
- Ended agents are hidden while a run is live; **show ended** shows them.
- Controls: show or hide ended, collapse all, expand all, refresh, and the time of the
  last read. The legend is on the Help tab.
- The run header counts live, working, parked, gone, queued, and ended agents.

## The background task count

- The count comes from Claude Code's Stop hook input, `background_tasks`: the work in
  flight in that session, such as a background shell or a subagent. Monitors do not
  count: the only one a role may run is the swarm's own listener. A test run the ledger
  starts does not count either.
- Each Stop of a role session records the count. A Stop without the field leaves it.
- Between Stops, the count goes up by one when the session starts a task: a `Bash` or
  `PowerShell` result with a `backgroundTaskId`, or an `Agent` result with status
  `async_launched`. See `post_any` and
  `post_activity` in [07-hooks-and-enforcement.md](07-hooks-and-enforcement.md).
- A task that ends, or that the session stops, leaves the count at the session's next
  Stop.
- An ended or queued agent, and an agent whose session is gone, show no count.

## Tasks

- Each role's own task is the item it owns: a Manager's phase, a Lead's module, a
  Coder's file. The Oracle's own task is **all phases**, the whole run. Its detail shows
  the run's PRD until the run has an outcome, then the outcome.
- A file task shows its file name only. Its detail starts with the full repo path.
- The task sits at the end of the row and gives way first: it shrinks before the agent's
  name, and a name too long for the room truncates from the left with a leading `…`
  (`wrap="truncate-start"`), so the end of the file name stays visible.
- Work that no agent owns yet appears under the agent it belongs to, in ledger order.
  Work a queued child will own sits on that child's row.
- A phase with no Manager brief yet shows the goal `phase_add` recorded as its brief,
  and its summary is the goal's first sentence. With neither, `has_brief` is false and
  the detail says "No brief recorded."
- Clicking a task opens its brief below it, with simple Markdown (headings, lists,
  bold, italic, code), and its latest review. One task is open at a time. Clicking the
  open text, another task, or any control closes it. The click starts a refresh that
  passes the task's id as `brief`, so only the open task's brief is read; the row shows
  "Reading the brief..." until it arrives, and the next refreshes keep passing the id
  while the task stays open.
- A working agent (its session is busy or running, and it is not queued, parked, or
  waiting on the user) swaps between `●` and `○` every second while the pane is open. An
  idle agent stays `○`.
- An agent with a test run in progress (the document's `testing`: a `test_runs` row of
  its own in state `running`) shows a turning half circle, `◐ ◓ ◑ ◒`, one step every
  500 ms while the pane is open. The test runs in its own process while the session is
  often idle or parked, so the mark takes the place of the idle and parked marks, a
  parked session with no process included. The ended, queued, and waiting marks win over
  it, and so does `✕` for a session that is gone and not parked. The mod ticks a counter
  every 500 ms, only while the pane is open and an agent works or tests.
- Each task's status glyph:
  - `!` red, **problem**: the file itself is incomplete or was released without
    finishing. Only a file shows it.
  - `✓` green, **done**: the item is approved and everything below it is done.
  - `○` grey, **waiting**: nothing has started.
  - `●` steel blue (`#5f87af`), **in progress**: anything else. The colour matches no
    role and no other status, so it never reads as the Driver or as a warning.
- Status rolls up: file, then module, then phase, then the run. A problem file counts
  as unfinished, so its module, phase, and the run show in progress, never `!`. A
  superseded file version counts as done and stops counting once a newer version
  exists, so a fix by a new or resumed agent clears the problem, and each parent shows
  in progress until its remaining work is done. A module approved with an accepted
  incomplete file stays in progress until the file is fixed.
