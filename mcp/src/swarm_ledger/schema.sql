CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY,
    prd TEXT,
    state TEXT NOT NULL,
    plugin_version TEXT,
    settings_json TEXT,
    outcome TEXT,
    -- Set by run_close: 'oracle' or 'launcher'. A closed run's state is 'closed'.
    closed_by TEXT,
    -- The Oracle's most recent repo_check result and the branch repo_branch_create made.
    repo_check_json TEXT,
    repo_checked_at TEXT,
    branch TEXT,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ended_at TEXT,
    watch_heartbeat_at TEXT,
    watch_expires_at TEXT,
    watch_owner TEXT,
    -- Set by a pause: when it began, the pauses.CHECKS name the watchdog tries on its timer
    -- to resume the run by itself, and the last time the user was notified about it.
    paused_at TEXT,
    pause_check TEXT,
    reminded_at TEXT
);

CREATE TABLE IF NOT EXISTS phases (
    phase_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    -- Set when phase_update moves the phase to handed_up. phase_review and the
    -- approved gate both measure freshness against this timestamp.
    handed_up_at TEXT,
    ended_at TEXT,
    -- Set by run_pause(phases=[...]) for a scoped pause; NULL for a phase that keeps going.
    paused_at TEXT,
    pause_reason TEXT
);

CREATE TABLE IF NOT EXISTS phase_goals (
    phase_id INTEGER PRIMARY KEY REFERENCES phases (phase_id) ON DELETE RESTRICT,
    goal TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS phase_deps (
    phase_id INTEGER NOT NULL REFERENCES phases (phase_id) ON DELETE RESTRICT,
    depends_on_phase_id INTEGER NOT NULL REFERENCES phases (phase_id) ON DELETE RESTRICT,
    PRIMARY KEY (phase_id, depends_on_phase_id)
);

CREATE TABLE IF NOT EXISTS modules (
    module_id INTEGER PRIMARY KEY,
    phase_id INTEGER NOT NULL REFERENCES phases (phase_id) ON DELETE RESTRICT,
    name TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS files (
    file_id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules (module_id) ON DELETE RESTRICT,
    path TEXT NOT NULL,
    test_path TEXT,
    -- Why a claimed file with code in the graph has no test file: the claim's own statement,
    -- which the phase review gate accepts and the Oracle reads.
    no_test_reason TEXT,
    -- No REFERENCES agents(agent_id): claim_file records the owner's name before
    -- the owner agent exists. brief_ack binds the name to an agent_id later.
    owner_agent_id TEXT,
    state TEXT NOT NULL,
    claimed_at TEXT,
    released_at TEXT,
    -- Set by hook 7 after a Coder's edit. handoff_submit refuses a self review
    -- older than this, so a stale review can never wave through a later edit.
    stale_since TEXT,
    -- Set for a generated file claimed as a product of its source file: it has the source's
    -- owner, rides the source's handoff, and takes the source's state.
    source_file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_files_path_live
    ON files (path) WHERE released_at IS NULL;

-- The paths a claim replaces: a move's old file and old test file. The claim's Coder
-- deletes them and re-anchors their graph nodes, but writes to neither.
CREATE TABLE IF NOT EXISTS file_moves (
    file_id INTEGER NOT NULL REFERENCES files (file_id) ON DELETE RESTRICT,
    path TEXT NOT NULL,
    PRIMARY KEY (file_id, path)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    runtime TEXT,
    model TEXT,
    effort TEXT,
    settings_json TEXT,
    parent_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    run_id INTEGER REFERENCES runs (run_id) ON DELETE RESTRICT,
    phase_id INTEGER REFERENCES phases (phase_id) ON DELETE RESTRICT,
    module_id INTEGER REFERENCES modules (module_id) ON DELETE RESTRICT,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    state TEXT NOT NULL,
    current_activity TEXT,
    phase_at_end TEXT,
    started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    ended_at TEXT,
    end_reason TEXT,
    last_heartbeat_at TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    cost_usd REAL,
    actual_model TEXT,
    background_tasks INTEGER,
    background_stopped_at TEXT,
    context_overflow_count INTEGER DEFAULT 0,
    -- The context size first seen after the last compaction; -1 until it is seen.
    compact_floor INTEGER,
    tool_uses INTEGER,
    transcript_path TEXT,
    session_name TEXT,
    bg_id TEXT,
    -- Set when the ledger resumes the session; cleared once the agent is matched to the
    -- resumed session's id. A hook from an unknown session whose id starts with bg_id
    -- re-keys the agent to that id.
    resume_started_at TEXT,
    -- When the ledger last resumed the session, and what the CLI answered and how the session
    -- registered. The watchdog turns a session that vanishes soon after into a resume_vanished
    -- event, then clears both.
    last_resume_at TEXT,
    last_resume_detail TEXT,
    -- The newest session id of this agent whose transcript file exists. A resumed session that
    -- dies before it writes a transcript leaves an id that `claude --resume` cannot open, so a
    -- resume starts from this id, never from the dead one.
    resume_from_id TEXT,
    -- The session ids this agent held before each re-key, as a JSON list, oldest first. A
    -- release and the watchdog stop the background entry of each one the listing still has.
    prior_session_ids TEXT,
    -- Set while the agent is live but its session is not running: the daemon retired it, or
    -- the ledger stopped an idle parent under memory pressure. Parking sets state to 'parked'
    -- and keeps the state it had in state_before_park; unparking puts that state back.
    parked_at TEXT,
    park_reason TEXT,
    state_before_park TEXT,
    -- The session's process, as the watchdog last saw it running. A release stops the processes
    -- its tool shells started, even after the session itself is gone.
    session_pid INTEGER,
    session_pid_created INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_name_live
    ON agents (name) WHERE ended_at IS NULL;

CREATE TABLE IF NOT EXISTS briefs (
    brief_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    parent_agent_id TEXT NOT NULL REFERENCES agents (agent_id) ON DELETE RESTRICT,
    child_name TEXT NOT NULL,
    child_role TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    body TEXT NOT NULL,
    phase_id INTEGER REFERENCES phases (phase_id) ON DELETE RESTRICT,
    module_id INTEGER REFERENCES modules (module_id) ON DELETE RESTRICT,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    -- The drive_findings this brief fixes, as a JSON list of finding ids. A child's brief
    -- inherits its parent's list unless brief_create names its own.
    finding_ids_json TEXT,
    -- The public contract of the child's file or module. A dependent's brief needs one on
    -- each dependency's latest brief.
    contract TEXT,
    -- The ended agent this brief's child replaces. brief_ack moves that agent's live children
    -- and briefs to the child, as it does for an ended agent of the same name.
    replaces_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    model_named_by_user INTEGER NOT NULL DEFAULT 0,
    -- A review brief: the handoff a fresh Coder reviews, and why when it is not its first.
    review_of_handoff_id INTEGER,
    review_reason TEXT,
    -- Set by the pre_ledger hook when the child's own session calls brief_get.
    last_read_by_child_at TEXT,
    acked_by_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    acked_at TEXT,
    -- Set when the parent cancels the brief before the child acks it (agent_release on the
    -- child's name). A voided brief counts as no brief.
    voided_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS module_deps (
    module_id INTEGER NOT NULL REFERENCES modules (module_id) ON DELETE RESTRICT,
    depends_on_module_id INTEGER NOT NULL REFERENCES modules (module_id) ON DELETE RESTRICT,
    PRIMARY KEY (module_id, depends_on_module_id)
);

CREATE TABLE IF NOT EXISTS file_deps (
    file_id INTEGER NOT NULL REFERENCES files (file_id) ON DELETE RESTRICT,
    depends_on_file_id INTEGER NOT NULL REFERENCES files (file_id) ON DELETE RESTRICT,
    PRIMARY KEY (file_id, depends_on_file_id)
);

CREATE TABLE IF NOT EXISTS reviews (
    review_id INTEGER PRIMARY KEY,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    module_id INTEGER REFERENCES modules (module_id) ON DELETE RESTRICT,
    phase_id INTEGER REFERENCES phases (phase_id) ON DELETE RESTRICT,
    reviewer_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    subject_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    kind TEXT NOT NULL,
    -- The handoff a Lead review scored; NULL for a self review and for reviews made before this column.
    handoff_id INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT,
    outcome TEXT,
    notes TEXT,
    applicable_json TEXT,
    -- For kind='manager': {"disagreement_notes": {file_id: note}}.
    -- For kind='oracle': {"low_score_notes": {file_id: note}}.
    details_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS scores (
    score_id INTEGER PRIMARY KEY,
    review_id INTEGER NOT NULL REFERENCES reviews (review_id) ON DELETE RESTRICT,
    dimension TEXT NOT NULL,
    criterion TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value BETWEEN 1 AND 10),
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS issues (
    issue_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    opened_by_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    title TEXT NOT NULL,
    body TEXT,
    state TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    escalated_to TEXT,
    dimension TEXT,
    criterion TEXT,
    closed_by_agent_id TEXT,
    resolution TEXT,
    closed_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS change_requests (
    cr_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    from_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    to_agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    path TEXT,
    state TEXT NOT NULL,
    body TEXT NOT NULL,
    decision_reason TEXT,
    accepted_at TEXT,
    -- The newest test_run_id at acceptance, 0 with none. Test evidence needs a higher id,
    -- so its order does not depend on the clock. NULL on a request accepted before the column.
    accepted_test_run_id INTEGER,
    completed_at TEXT,
    completion_notes TEXT,
    evidence_test_run_id INTEGER REFERENCES test_runs (test_run_id) ON DELETE RESTRICT,
    -- For a file with no test_path: the file's handoff submitted after acceptance.
    evidence_handoff_id INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT,
    verified_at TEXT,
    verify_notes TEXT,
    decided_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS test_runs (
    test_run_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    scope TEXT NOT NULL,
    target TEXT,
    command TEXT,
    -- A run that applies more than one command (settings.test_command_by_path) lists
    -- them as JSON [{prefix, command}], and command joins them.
    command_parts_json TEXT,
    exit_code INTEGER,
    passed INTEGER,
    failed INTEGER,
    skipped INTEGER,
    output TEXT,
    -- The working tree's state when the run started, and the earlier run a reuse copies.
    fingerprint TEXT,
    reused_from INTEGER REFERENCES test_runs (test_run_id) ON DELETE RESTRICT,
    -- running until the runner process records it; then done, stale (the working tree
    -- changed during a full run), or abandoned (the runner died before it recorded).
    state TEXT NOT NULL DEFAULT 'done',
    reason TEXT,
    errors INTEGER,
    -- Skips that matched the settings' allowed_skips, which count as clean.
    allowed_skipped INTEGER NOT NULL DEFAULT 0,
    skip_patterns_json TEXT,
    claimed_json TEXT,
    timeout_s INTEGER,
    runner_pid INTEGER,
    duration_ms INTEGER,
    finished_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    -- A full run also runs the profile's build_command once its tests pass. build_command is
    -- set when the run starts; build_exit_code stays NULL until the build ends (-1: timed out).
    build_command TEXT,
    -- A build of more than one command (settings.build_command_by_path) lists them as JSON
    -- [{prefix, command}], and build_command joins them.
    build_parts_json TEXT,
    build_exit_code INTEGER,
    build_output TEXT,
    build_duration_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_test_runs_running
    ON test_runs (run_id) WHERE state = 'running';

CREATE TABLE IF NOT EXISTS guidelines (
    guideline_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS departures (
    departure_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    guideline_id INTEGER REFERENCES guidelines (guideline_id) ON DELETE RESTRICT,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    handoff_id INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    body TEXT NOT NULL,
    decided_by TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    decided_at TEXT,
    decision_reason TEXT,
    solution TEXT,
    -- The role whose decision is next: lead, manager, or oracle. NULL once no decision
    -- is pending. departure_decisions holds every decision made.
    level TEXT,
    signed_off_at TEXT,
    reworked_at TEXT,
    reworked_by_handoff_id INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS departure_decisions (
    decision_id INTEGER PRIMARY KEY,
    departure_id INTEGER NOT NULL REFERENCES departures (departure_id) ON DELETE RESTRICT,
    role TEXT NOT NULL,
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    solution TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS versions (
    version_id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files (file_id) ON DELETE RESTRICT,
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    -- Path to the human-readable file copy, relative to the records folder.
    -- The BLOB above is authoritative; this is what version_restore reads.
    stored_path TEXT,
    -- 1 when the version records the file's deletion: content is empty, stored_path NULL.
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files (file_id) ON DELETE RESTRICT,
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    test_run_id INTEGER REFERENCES test_runs (test_run_id) ON DELETE RESTRICT,
    version_id INTEGER REFERENCES versions (version_id) ON DELETE RESTRICT,
    test_version_id INTEGER REFERENCES versions (version_id) ON DELETE RESTRICT,
    self_review_id INTEGER REFERENCES reviews (review_id) ON DELETE RESTRICT,
    open_issues_json TEXT,
    departures_json TEXT,
    state TEXT NOT NULL,
    compared_at TEXT,
    decided_notes TEXT,
    -- Dimensions approve() accepted below target but at or above the floor, once the
    -- file's last escalation round ran out. NULL when approval was a full pass.
    floor_pass_json TEXT,
    -- Set on a reviewing Coder's handoff: 'no change', 'fixed', or 'cannot fix', and its marks.
    review_result TEXT,
    review_marks_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    decided_at TEXT,
    decided_by TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files (file_id) ON DELETE RESTRICT,
    handoff_id INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT,
    issue_ids_json TEXT,
    targeted_json TEXT,
    outcome TEXT,
    -- The handoff attempt_record last compared, which approve() requires to be the one it
    -- approves. The outcome can come from an earlier handoff of the same attempt.
    classified_handoff_id INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT,
    round INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS deferrals (
    deferral_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    file_id INTEGER REFERENCES files (file_id) ON DELETE RESTRICT,
    proposed_by TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    reason TEXT NOT NULL,
    -- file, module, cross_module, phase, plan, or prd: the level that decides it.
    kind TEXT,
    -- A dispute: the agent names on the other side, and the closest shared ancestor who
    -- alone decides it.
    parties_json TEXT,
    arbiter_agent_id TEXT,
    -- For accept_incomplete: the Coder's open issue strings and the file's open issue ids.
    open_issues_json TEXT,
    issue_ids_json TEXT,
    -- For a prd deferral: the user_chat directive the decision rests on.
    directive_id INTEGER REFERENCES directives (directive_id) ON DELETE RESTRICT,
    -- For file_accept_incomplete: the test run ids that cover the file, as a JSON list.
    evidence_json TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    decided_by TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    decision_reason TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    decided_at TEXT
);

-- type is blocked, question, done, or change; NULL on a message the ledger wrote itself.
-- No comment goes in the column list: older SQLite then cannot drop the last column.
CREATE TABLE IF NOT EXISTS messages (
    message_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    from_name TEXT NOT NULL,
    to_name TEXT NOT NULL,
    body TEXT NOT NULL,
    read_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    claim_id TEXT,
    claimed_at TEXT,
    type TEXT,
    records_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_unread
    ON messages (run_id, to_name, read_at);

-- File text a writer stored for a reader to check before a Write of draft:<id> writes it.
-- base_sha256 is the file's digest at the save, NULL when no file existed.
CREATE TABLE IF NOT EXISTS drafts (
    draft_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT NOT NULL REFERENCES agents (agent_id) ON DELETE RESTRICT,
    path TEXT NOT NULL,
    content TEXT NOT NULL,
    lines INTEGER NOT NULL,
    base_sha256 TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS directives (
    directive_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    source TEXT NOT NULL,
    sender_name TEXT,
    body TEXT NOT NULL,
    reply_to INTEGER REFERENCES directives (directive_id) ON DELETE RESTRICT,
    state TEXT NOT NULL DEFAULT 'open',
    outcome TEXT,
    resolved_at TEXT,
    resolution TEXT,
    notified_at TEXT,
    seen_at TEXT,
    queued_at TEXT,
    queue_note TEXT,
    -- Set when outcome is set to needs_user, and left in place after a later
    -- resolve overwrites outcome/resolution, so the report can still show what
    -- was asked. report_build's notifications section reads this column.
    question TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS overrides (
    override_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    rule TEXT NOT NULL,
    target_agent_name TEXT NOT NULL,
    target TEXT,
    reason TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS ideas (
    idea_id INTEGER PRIMARY KEY,
    issue_id INTEGER NOT NULL REFERENCES issues (issue_id) ON DELETE RESTRICT,
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    body TEXT NOT NULL,
    outcome TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS agent_events (
    event_id INTEGER PRIMARY KEY,
    agent_id TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT,
    at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- The messages the ledger wrote for a session the Oracle may message only with them.
CREATE TABLE IF NOT EXISTS wake_texts (
    wake_text_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    session_name TEXT NOT NULL,
    text TEXT NOT NULL,
    UNIQUE (run_id, session_name, text)
);

CREATE TABLE IF NOT EXISTS wakeups (
    wakeup_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES runs (run_id) ON DELETE RESTRICT,
    from_agent_id TEXT NOT NULL,
    to_agent_id TEXT NOT NULL,
    to_name TEXT NOT NULL,
    to_session_name TEXT NOT NULL,
    reason TEXT NOT NULL,
    pointer TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    sent_at TEXT,
    paid_by_send INTEGER NOT NULL DEFAULT 0,
    -- 0: never held. 1: held while the reader's other children work. 2: released.
    hold INTEGER NOT NULL DEFAULT 0,
    released_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_wakeups_owed
    ON wakeups (from_agent_id) WHERE sent_at IS NULL;

CREATE TABLE IF NOT EXISTS file_waits (
    wait_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT NOT NULL REFERENCES agents (agent_id) ON DELETE RESTRICT,
    path TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    closed_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_file_waits_open
    ON file_waits (agent_id, path) WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS mod_sessions (
    session_id TEXT PRIMARY KEY,
    seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS watchdog_findings (
    finding_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    reported_at TEXT,
    directive_id INTEGER REFERENCES directives (directive_id) ON DELETE RESTRICT,
    cleared_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_watchdog_findings_live
    ON watchdog_findings (run_id, agent_id, kind) WHERE cleared_at IS NULL;

-- A role session's call that Claude Code would ask the person about, held by the mod for
-- the run panel to answer until expires_at. state: open, allowed, denied, expired, or
-- withdrawn.
CREATE TABLE IF NOT EXISTS permission_requests (
    request_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT NOT NULL REFERENCES agents (agent_id) ON DELETE RESTRICT,
    tool TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    expires_at TEXT NOT NULL,
    answered_at TEXT,
    answered_by TEXT,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_permission_requests_open
    ON permission_requests (run_id) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS drive_requests (
    request_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    -- driver-e<ordinal> is the exploration number in this run's session name.
    ordinal INTEGER NOT NULL,
    opened_by TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    focus TEXT NOT NULL,
    -- The Driver session drive_request starts for this exploration; set once agent_spawn
    -- returns, so it is NULL for the instant between the two calls.
    agent_id TEXT REFERENCES agents (agent_id) ON DELETE RESTRICT,
    -- open, done (drive_done), or abandoned (the Driver was released, or drive_unavailable
    -- closed it). An abandoned exploration never counts as clean.
    state TEXT NOT NULL DEFAULT 'open',
    opened_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    done_at TEXT,
    last_checkin_at TEXT,
    last_covered TEXT,
    last_steps TEXT,
    last_notes TEXT,
    -- Set by the pre_skill hook when the Driver invokes map-test; map-explore waits on it.
    map_test_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_drive_requests_open
    ON drive_requests (run_id) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS drive_findings (
    finding_id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL REFERENCES drive_requests (request_id) ON DELETE RESTRICT,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    -- The check, the location, and what it saw: matches an issue across explorations.
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    steps TEXT,
    expected TEXT,
    actual TEXT,
    severity TEXT NOT NULL,
    area TEXT,
    -- Paths into cartographer's run folder, knowledge/cartographer/runs/<run-id>/.
    evidence_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_drive_findings_fingerprint
    ON drive_findings (run_id, fingerprint);

-- One row per fingerprint or area a Driver stop rule names. kind 'finding' stops fixes for
-- that fingerprint for the rest of the run; kind 'pattern' pauses fixes for that area and
-- fingerprint while its directive is open; kind 'stalled' ends the loop.
CREATE TABLE IF NOT EXISTS drive_stops (
    stop_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    directive_id INTEGER NOT NULL REFERENCES directives (directive_id) ON DELETE RESTRICT,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    fingerprint TEXT,
    area TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_drive_stops_run
    ON drive_stops (run_id, kind);

CREATE TABLE IF NOT EXISTS notifications (
    notification_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    -- done, warning, or error.
    kind TEXT NOT NULL,
    -- One row per event: drive_done:<request_id>, directive:<directive_id>,
    -- drive_unavailable:<directive_id>, issue:<issue_id> for an issue that ended its
    -- last round below the floor, pause:<event_id>, needs_user:<directive_id>,
    -- resumed:<event_id>, oracle_unreachable:<directive_id>, phase_approved:<phase_id>,
    -- module_approved:<review_id>, or run_finished:<run_id>.
    event_key TEXT NOT NULL,
    message TEXT NOT NULL,
    -- 1 when the type's channels (settings notify and notify_events) hold push: the run's
    -- Oracle owes a PushNotification. A type with no channel records no row.
    push_owed INTEGER NOT NULL DEFAULT 0,
    -- Set when the Oracle's watchdog Monitor printed the owed call.
    announced_at TEXT,
    -- Set by post_any on the Oracle's PushNotification call, whatever its result text.
    sent_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_event
    ON notifications (run_id, event_key);

-- One row per Grep or Glob a swarm role ran: what the code graph did not answer.
CREATE TABLE IF NOT EXISTS graph_gaps (
    gap_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    agent_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    pattern TEXT,
    path TEXT,
    results_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- A spawn agent_spawn held back because free memory minus the role's estimate was below
-- memory.headroom_mb. The watchdog starts it when memory frees, oldest first.
CREATE TABLE IF NOT EXISTS spawn_queue (
    queue_id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs (run_id) ON DELETE RESTRICT,
    brief_id INTEGER NOT NULL REFERENCES briefs (brief_id) ON DELETE RESTRICT,
    child_name TEXT NOT NULL,
    role TEXT NOT NULL,
    parent_agent_id TEXT NOT NULL,
    -- queued, started, or dropped.
    state TEXT NOT NULL DEFAULT 'queued',
    reason TEXT,
    -- The started session's id.
    agent_id TEXT,
    queued_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_spawn_queue_waiting
    ON spawn_queue (child_name) WHERE state = 'queued';

-- The mean resident memory the watchdog measured for each role's sessions.
CREATE TABLE IF NOT EXISTS memory_estimates (
    role TEXT PRIMARY KEY,
    mean_mb INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

-- The processes a release found under the released agent's session: the session's own
-- process and every process its tool shells started. The watchdog reports one still running.
CREATE TABLE IF NOT EXISTS released_processes (
    agent_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    created INTEGER,
    name TEXT,
    is_session INTEGER NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (agent_id, pid)
);

-- Lookups the server and the watchdog run constantly. Each is IF NOT EXISTS, like every
-- statement here, so an existing ledger gains them on its next open.
CREATE INDEX IF NOT EXISTS idx_files_module ON files (module_id);
CREATE INDEX IF NOT EXISTS idx_handoffs_file ON handoffs (file_id);
CREATE INDEX IF NOT EXISTS idx_reviews_file_kind ON reviews (file_id, kind);
CREATE INDEX IF NOT EXISTS idx_scores_review ON scores (review_id);
CREATE INDEX IF NOT EXISTS idx_issues_file_state ON issues (file_id, state);
CREATE INDEX IF NOT EXISTS idx_briefs_child ON briefs (child_name);
CREATE INDEX IF NOT EXISTS idx_agents_run ON agents (run_id);
CREATE INDEX IF NOT EXISTS idx_agent_events_agent ON agent_events (agent_id);
CREATE INDEX IF NOT EXISTS idx_wakeups_to_agent ON wakeups (to_agent_id);
