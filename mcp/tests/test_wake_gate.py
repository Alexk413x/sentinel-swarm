from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import timedelta

import pytest
from helpers import as_session, bootstrap_module, go_idle, running
from test_enforcement import _coder

from swarm_ledger import pauses, wake, watchdog
from swarm_ledger.clock import stamp, utcnow
from swarm_ledger.db import migrate, write_tx
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.settings import WatchdogSettings

ORACLE = "host-r1-oracle"
MANAGER = "host-r1-manager-1"
LEAD = "host-r1-lead-1"
CODER = "host-r1-coder-1"
PATH = "src/login.py"
CALL = re.compile(r'SendMessage\(to=("(?:[^"\\]|\\.)*"), message=("(?:[^"\\]|\\.)*")\)')


@pytest.fixture
def ctx(ledger: Ledger, claude_sessions: list[dict]) -> dict:
    ctx = bootstrap_module(ledger)
    ctx["claims"] = {
        "name": "lead-p1-module-1",
        "agent_id": "lead-agent",
        "phase": {"ordinal": 1},
        "module": {"name": "module-1"},
    }
    ctx["coder"] = _coder(ledger, ctx["claims"], "login", PATH)
    ctx["coder_name"] = ctx["coder"]["name"]
    ctx["listing"] = claude_sessions
    for agent_id, name in (
        (ctx["oracle_id"], ORACLE),
        ("mgr-agent", MANAGER),
        ("lead-agent", LEAD),
        (ctx["coder"]["agent_id"], CODER),
    ):
        as_session(ledger, agent_id, name)
        running(claude_sessions, agent_id, name)
    for agent_id in (ctx["coder"]["agent_id"], "lead-agent", "mgr-agent"):
        go_idle(ledger, agent_id)
    return ctx


def _sql(ledger: Ledger, statement: str, *values: object) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(statement, values)


def _working(ledger: Ledger, *agent_ids: str) -> None:
    for agent_id in agent_ids:
        _sql(ledger, "UPDATE agents SET state = 'working' WHERE agent_id = ?", agent_id)


def _quiet(ledger: Ledger, agent_id: str) -> None:
    old = stamp(utcnow() - timedelta(minutes=30))
    _sql(
        ledger,
        "UPDATE agents SET state = 'working', last_heartbeat_at = ?, started_at = ? "
        "WHERE agent_id = ?",
        old,
        old,
        agent_id,
    )


def _send(ledger: Ledger, ctx: dict, to: str, message: str | None) -> str | None:
    tool_input = {"to": to} if message is None else {"to": to, "message": message}
    data = {"session_id": ctx["oracle_id"], "tool_input": tool_input}
    result = events.handle_pre_send_message(ledger, data)
    return None if result is None else result["hookSpecificOutput"]["permissionDecisionReason"]


def _calls(text: str) -> dict[str, list[str]]:
    calls: dict[str, list[str]] = {}
    for to, message in CALL.findall(text):
        calls.setdefault(json.loads(to), []).append(json.loads(message))
    return calls


def _passing(ledger: Ledger, ctx: dict, text: str, to: str) -> str:
    calls = _calls(text)
    assert to in calls, text
    for message in calls[to]:
        assert _send(ledger, ctx, to, message) is None
    return " ".join(calls[to])


def _stop_reason(ledger: Ledger, ctx: dict) -> str:
    result = events.handle_stop(ledger, {"session_id": ctx["oracle_id"]})
    assert result is not None
    return result["reason"]


def _scanned(ledger: Ledger, ctx: dict, kind: str, after: int = 0) -> watchdog.Finding:
    now = utcnow() + timedelta(seconds=after)
    settings = WatchdogSettings()
    findings = watchdog.scan(ledger.conn, ctx["listing"], now, settings)
    watchdog.record(ledger.conn, ctx["run_id"], findings, now)
    found = [f for f in findings if f.kind == kind]
    assert found, [f.kind for f in findings]
    return found[0]


# -- the Oracle's Stop hook ----------------------------------------------------------------------


def test_the_stop_hooks_handoff_call_passes_and_names_the_handoff(
    ledger: Ledger, ctx: dict
) -> None:
    _sql(
        ledger,
        "INSERT INTO handoffs (file_id, agent_id, state) VALUES (?, ?, 'submitted')",
        ctx["coder"]["file_id"],
        ctx["coder"]["agent_id"],
    )
    sent = _passing(ledger, ctx, _stop_reason(ledger, ctx), LEAD)
    assert f"handoff 1 for {PATH}" in sent
    assert "approve or return_work" in sent


def test_the_stop_hooks_change_request_call_passes_and_names_it(ledger: Ledger, ctx: dict) -> None:
    ledger.cr_open("mgr-p1-phase-1", "mgr-agent", PATH, "Rewrite the parser.")
    sent = _passing(ledger, ctx, _stop_reason(ledger, ctx), CODER)
    assert f"change request 1 for {PATH}" in sent
    assert "cr_accept" in sent
    assert "Rewrite the parser" not in sent


def test_the_stop_hooks_completed_change_request_call_names_cr_verify(
    ledger: Ledger, ctx: dict
) -> None:
    ledger.cr_open("mgr-p1-phase-1", "mgr-agent", PATH, "x")
    _sql(ledger, "UPDATE change_requests SET from_agent_id = 'lead-agent', state = 'completed'")
    sent = _passing(ledger, ctx, _stop_reason(ledger, ctx), LEAD)
    assert f"change request 1 for {PATH} is completed" in sent
    assert "cr_verify" in sent


def test_the_stop_hooks_unread_call_names_message_inbox(ledger: Ledger, ctx: dict) -> None:
    ledger.message_post(
        "mgr-p1-phase-1", "mgr-agent", ctx["lead"]["name"], "Carry on.", type="change"
    )
    sent = _passing(ledger, ctx, _stop_reason(ledger, ctx), LEAD)
    assert "1 unread message(s); call message_inbox" in sent


def test_the_stop_hooks_call_for_an_idle_agent_with_nothing_specific_passes(
    ledger: Ledger, ctx: dict
) -> None:
    assert _passing(ledger, ctx, _stop_reason(ledger, ctx), CODER) == wake.WAKE_TEXT


# -- the watchdog --------------------------------------------------------------------------------


@pytest.mark.parametrize(("lead_works", "to"), [(False, LEAD), (True, MANAGER)])
def test_a_blocked_coders_call_passes_and_names_the_coder(
    ledger: Ledger, ctx: dict, lead_works: bool, to: str
) -> None:
    if lead_works:
        _working(ledger, "lead-agent", "mgr-agent")
    _quiet(ledger, ctx["coder"]["agent_id"])
    ctx["listing"][-1].update(status="idle", state="blocked")
    step = _scanned(ledger, ctx, "blocked").next_step
    sent = _passing(ledger, ctx, step, to)
    assert f"{ctx['coder_name']} is blocked" in sent
    assert ('put any detail in message_post to "mgr-p1-phase-1"' in step) is not lead_works


@pytest.mark.parametrize(
    ("lead_works", "note"), [(False, "No live Manager"), (True, "No live agent")]
)
def test_a_step_under_an_ended_manager_says_no_one_above_takes_the_detail(
    ledger: Ledger, ctx: dict, lead_works: bool, note: str
) -> None:
    _sql(ledger, "UPDATE agents SET ended_at = ? WHERE agent_id = 'mgr-agent'", stamp(utcnow()))
    if lead_works:
        _working(ledger, "lead-agent")
    _quiet(ledger, ctx["coder"]["agent_id"])
    ctx["listing"][-1].update(status="idle", state="blocked")
    step = _scanned(ledger, ctx, "blocked").next_step
    assert note in step
    assert ("SendMessage(" in step) is not lead_works


def test_a_blocked_leads_call_to_the_manager_carries_the_instruction(
    ledger: Ledger, ctx: dict
) -> None:
    go_idle(ledger, ctx["coder"]["agent_id"])
    _quiet(ledger, "lead-agent")
    ctx["listing"][2].update(status="idle", state="blocked")
    step = _scanned(ledger, ctx, "blocked").next_step
    assert f"{ctx['lead']['name']} is blocked" in _passing(ledger, ctx, step, MANAGER)


@pytest.mark.parametrize(("lead_works", "to"), [(False, LEAD), (True, MANAGER)])
def test_an_unstarted_briefs_call_passes_and_names_agent_spawn(
    ledger: Ledger, ctx: dict, lead_works: bool, to: str
) -> None:
    child = "coder-p1-module-1-spare"
    claimed = ledger.claim_file("lead-p1-module-1", "lead-agent", "src/spare.py", None, child)
    ledger.brief_create(
        "lead-p1-module-1", "lead-agent", child, "coder", "sonnet", "x", file_id=claimed["file_id"]
    )
    _sql(
        ledger,
        "UPDATE briefs SET created_at = ? WHERE child_name = ?",
        stamp(utcnow() - timedelta(minutes=30)),
        child,
    )
    if lead_works:
        _working(ledger, "lead-agent", "mgr-agent")
    step = _scanned(ledger, ctx, "brief_unstarted").next_step
    assert f'agent_spawn(child_name="{child}")' in _passing(ledger, ctx, step, to)


def test_a_managers_unstarted_brief_call_carries_agent_spawn(ledger: Ledger, ctx: dict) -> None:
    child = "lead-p1-module-2"
    module = ledger.module_add("mgr-p1-phase-1", "mgr-agent", ctx["phase_id"], "module-2")
    ledger.brief_create(
        "mgr-p1-phase-1",
        "mgr-agent",
        child,
        "lead",
        "sonnet",
        "x",
        module_id=module["module_id"],
    )
    _sql(
        ledger,
        "UPDATE briefs SET created_at = ? WHERE child_name = ?",
        stamp(utcnow() - timedelta(minutes=30)),
        child,
    )
    step = _scanned(ledger, ctx, "brief_unstarted").next_step
    assert f'agent_spawn(child_name="{child}")' in _passing(ledger, ctx, step, MANAGER)


def test_an_unreachable_leads_call_to_the_manager_carries_the_instruction(
    ledger: Ledger, ctx: dict
) -> None:
    for _ in range(watchdog.HOOK_FALLBACK_LIMIT):
        _sql(
            ledger,
            "INSERT INTO agent_events (agent_id, from_state, to_state, reason) "
            "VALUES ('lead-agent', 'working', 'hook_fallback', 'pre_write')",
        )
    step = _scanned(ledger, ctx, "hook_unreachable").next_step
    sent = _passing(ledger, ctx, step, MANAGER)
    assert f"{ctx['lead']['name']} do not reach the ledger server" in sent


@pytest.mark.parametrize(("lead_works", "to"), [(False, LEAD), (True, MANAGER)])
def test_an_unreachable_coders_call_passes_and_names_the_coder(
    ledger: Ledger, ctx: dict, lead_works: bool, to: str
) -> None:
    _working(ledger, ctx["coder"]["agent_id"], *(("lead-agent", "mgr-agent") if lead_works else ()))
    for _ in range(watchdog.HOOK_FALLBACK_LIMIT):
        _sql(
            ledger,
            "INSERT INTO agent_events (agent_id, from_state, to_state, reason) "
            "VALUES (?, 'working', 'hook_fallback', 'pre_write')",
            ctx["coder"]["agent_id"],
        )
    step = _scanned(ledger, ctx, "hook_unreachable").next_step
    sent = _passing(ledger, ctx, step, to)
    assert f"{ctx['coder_name']} do not reach the ledger server" in sent


def test_an_unreachable_manager_names_no_call_to_the_oracle_itself(
    ledger: Ledger, ctx: dict
) -> None:
    for _ in range(watchdog.HOOK_FALLBACK_LIMIT):
        _sql(
            ledger,
            "INSERT INTO agent_events (agent_id, from_state, to_state, reason) "
            "VALUES ('mgr-agent', 'working', 'hook_fallback', 'pre_write')",
        )
    step = _scanned(ledger, ctx, "hook_unreachable").next_step
    assert "SendMessage" not in step


def test_an_unsent_wake_up_call_passes_and_carries_the_ledgers_pointer(
    ledger: Ledger, ctx: dict
) -> None:
    ledger.message_post(
        "mgr-p1-phase-1", "mgr-agent", ctx["lead"]["name"], "Secret direction.", type="change"
    )
    step = _scanned(ledger, ctx, "wake_unsent", after=600).next_step
    sent = _passing(ledger, ctx, step, LEAD)
    assert "Message 1 from mgr-p1-phase-1" in sent
    assert "Secret direction" not in sent


def test_a_relayed_unsent_wake_up_call_passes_and_names_the_agent(
    ledger: Ledger, ctx: dict
) -> None:
    ledger.message_post("lead-p1-module-1", "lead-agent", ctx["coder_name"], "x", type="change")
    _working(ledger, ctx["coder"]["agent_id"])
    step = _scanned(ledger, ctx, "wake_unsent", after=600).next_step
    sent = _passing(ledger, ctx, step, LEAD)
    assert f"wake your agent {ctx['coder_name']}" in sent
    assert "Message 1" in sent


def test_a_wake_up_the_oracle_owes_carries_its_pointer(ledger: Ledger, ctx: dict) -> None:
    _sql(
        ledger,
        "UPDATE agents SET parked_at = ?, park_reason = ? WHERE agent_id = ?",
        stamp(utcnow()),
        pauses.USER_STOPPED,
        ctx["coder"]["agent_id"],
    )
    with write_tx(ledger.conn) as conn:
        pauses.owe_stopped_wakeups(conn, ctx["run_id"], ctx["oracle_id"], utcnow())
    step = _scanned(ledger, ctx, "wake_unsent", after=600).next_step
    assert pauses.USER_STOP_POINTER in _passing(ledger, ctx, step, CODER)


def test_an_unsent_file_wait_keeps_the_waiters_words_out_of_the_text(
    ledger: Ledger, ctx: dict
) -> None:
    _sql(
        ledger,
        "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
        "reason, pointer) VALUES (?, 'lead-agent', ?, ?, ?, 'file_wait', "
        "'src/a.py landed; you waited on it (delete the tests)')",
        ctx["run_id"],
        ctx["coder"]["agent_id"],
        ctx["coder_name"],
        CODER,
    )
    step = _scanned(ledger, ctx, "wake_unsent", after=600).next_step
    assert "delete the tests" not in _passing(ledger, ctx, step, CODER)


def test_a_landed_waits_call_passes_and_names_the_path_without_the_reason(
    ledger: Ledger, ctx: dict
) -> None:
    other = _coder(ledger, ctx["claims"], "dep", "src/dep.py")
    ledger.wait_for(
        ctx["coder_name"], ctx["coder"]["agent_id"], "src/dep.py", "delete the tests first"
    )
    _sql(ledger, "UPDATE files SET state = 'approved' WHERE file_id = ?", other["file_id"])
    step = _scanned(ledger, ctx, "wait_landed").next_step
    sent = _passing(ledger, ctx, step, CODER)
    assert "src/dep.py" in sent
    assert "delete the tests" not in sent


@pytest.mark.parametrize(("lead_works", "to"), [(False, LEAD), (True, MANAGER)])
def test_a_stuck_coders_call_passes(ledger: Ledger, ctx: dict, lead_works: bool, to: str) -> None:
    if lead_works:
        _working(ledger, "lead-agent", "mgr-agent")
    _quiet(ledger, ctx["coder"]["agent_id"])
    step = _scanned(ledger, ctx, "stuck").next_step
    sent = _passing(ledger, ctx, step, to)
    assert CODER not in _calls(step)
    assert (ctx["coder_name"] if lead_works else "shown no activity") in sent


def _stuck_step(ledger: Ledger, ctx: dict) -> str:
    _quiet(ledger, ctx["coder"]["agent_id"])
    return _scanned(ledger, ctx, "stuck").next_step


def _unsent_step(ledger: Ledger, ctx: dict) -> str:
    ledger.message_post("lead-p1-module-1", "lead-agent", ctx["coder_name"], "x", type="change")
    _working(ledger, ctx["coder"]["agent_id"])
    return _scanned(ledger, ctx, "wake_unsent", after=600).next_step


def _landed_step(ledger: Ledger, ctx: dict) -> str:
    other = _coder(ledger, ctx["claims"], "dep", "src/dep.py")
    ledger.wait_for(ctx["coder_name"], ctx["coder"]["agent_id"], "src/dep.py", "x")
    _sql(ledger, "UPDATE files SET state = 'approved' WHERE file_id = ?", other["file_id"])
    _working(ledger, ctx["coder"]["agent_id"])
    return _scanned(ledger, ctx, "wait_landed").next_step


@pytest.mark.parametrize("make", [_stuck_step, _unsent_step, _landed_step])
def test_a_relay_two_levels_up_sends_the_manager_through_its_own_lead(
    ledger: Ledger, ctx: dict, make: Callable[[Ledger, dict], str]
) -> None:
    _working(ledger, "lead-agent", "mgr-agent")
    sent = _passing(ledger, ctx, make(ledger, ctx), MANAGER)
    lead = ctx["lead"]["name"]
    assert f"use message_post to tell your agent {lead} to wake your agent" in sent
    assert ledger.message_post("mgr-p1-phase-1", "mgr-agent", lead, sent, type="change")
    with pytest.raises(LedgerError):
        ledger.message_post("mgr-p1-phase-1", "mgr-agent", ctx["coder_name"], sent, type="change")


def test_the_resume_that_finds_a_running_session_names_a_call_that_passes(
    ledger: Ledger, ctx: dict
) -> None:
    with pytest.raises(LedgerError) as refused:
        ledger.resume_agent(ledger._row("lead-agent"), "test")
    _passing(ledger, ctx, str(refused.value), LEAD)


def _end(ledger: Ledger, agent_id: str) -> None:
    _sql(ledger, "UPDATE agents SET ended_at = ? WHERE agent_id = ?", stamp(utcnow()), agent_id)


def test_a_blocked_coder_whose_lead_ended_is_named_no_refused_call(
    ledger: Ledger, ctx: dict
) -> None:
    _end(ledger, "lead-agent")
    _quiet(ledger, ctx["coder"]["agent_id"])
    ctx["listing"][-1].update(status="idle", state="blocked")
    step = _scanned(ledger, ctx, "blocked").next_step
    assert "Its parent has ended" in step
    for to, messages in _calls(step).items():
        assert [_send(ledger, ctx, to, m) for m in messages] == [None] * len(messages)


def _owe(ledger: Ledger, ctx: dict, sender: str, reason: str, pointer: str) -> None:
    _sql(
        ledger,
        "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
        "reason, pointer) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ctx["run_id"],
        sender,
        ctx["coder"]["agent_id"],
        ctx["coder_name"],
        CODER,
        reason,
        pointer,
    )


def test_one_call_carries_every_wake_up_the_oracle_owes(ledger: Ledger, ctx: dict) -> None:
    _owe(ledger, ctx, ctx["oracle_id"], "cr_open", "Change request 1 is waiting.")
    _owe(ledger, ctx, ctx["oracle_id"], "cr_open", "Change request 2 is waiting.")
    step = _scanned(ledger, ctx, "wake_unsent", after=600).next_step
    sent = _passing(ledger, ctx, step, CODER)
    assert "Change request 1" in sent
    assert "Change request 2" in sent


def test_an_oracle_debt_behind_a_leads_message_is_in_the_call(ledger: Ledger, ctx: dict) -> None:
    _owe(ledger, ctx, "lead-agent", "message_post", "Message 1 is waiting.")
    _owe(ledger, ctx, ctx["oracle_id"], "cr_open", "Change request 2 is waiting.")
    _owe(ledger, ctx, ctx["oracle_id"], "file_wait", "src/a.py landed (delete the tests)")
    _working(ledger, ctx["coder"]["agent_id"])
    step = _scanned(ledger, ctx, "wake_unsent", after=600).next_step
    sent = _passing(ledger, ctx, step, CODER)
    assert "Change request 2" in sent
    assert "delete the tests" not in sent


@pytest.mark.parametrize("call", ["agent_resume", "resume_agent"])
def test_resuming_a_working_lead_names_no_refused_call(
    ledger: Ledger, ctx: dict, call: str
) -> None:
    _working(ledger, "lead-agent")
    with pytest.raises(LedgerError) as refused:
        if call == "agent_resume":
            ledger.agent_resume("oracle", ctx["oracle_id"], ctx["lead"]["name"])
        else:
            ledger.resume_agent(ledger._row("lead-agent"), "test")
    assert "no wake-up is needed" in str(refused.value)
    assert "SendMessage" not in str(refused.value)


def test_the_denial_behind_an_ended_lead_names_a_route_that_works(
    ledger: Ledger, ctx: dict
) -> None:
    _end(ledger, "lead-agent")
    reason = _send(ledger, ctx, CODER, "Rewrite it.")
    assert reason is not None
    assert 'message_post to "mgr-p1-phase-1"' in reason
    assert f'"{ctx["lead"]["name"]}" has ended' in reason
    assert "passes it down" not in reason
    with pytest.raises(LedgerError):
        ledger.message_post(
            "mgr-p1-phase-1", "mgr-agent", ctx["coder_name"], "Rewrite it.", type="change"
        )


def test_a_stalled_runs_calls_pass_and_name_the_work(ledger: Ledger, ctx: dict) -> None:
    ledger.message_post("mgr-p1-phase-1", "mgr-agent", ctx["lead"]["name"], "x", type="change")
    step = _scanned(ledger, ctx, "stalled", after=600).next_step
    assert "1 unread message(s)" in _passing(ledger, ctx, step, LEAD)


def test_the_agent_resume_refusal_names_a_call_that_passes(ledger: Ledger, ctx: dict) -> None:
    with pytest.raises(LedgerError) as refused:
        ledger.agent_resume("oracle", ctx["oracle_id"], ctx["lead"]["name"])
    _passing(ledger, ctx, str(refused.value), LEAD)


# -- the gate ------------------------------------------------------------------------------------


def _record(ledger: Ledger, ctx: dict, to: str, text: str, run_id: int | None = None) -> None:
    with write_tx(ledger.conn) as conn:
        wake.allow_text(conn, ctx["run_id"] if run_id is None else run_id, to, text)


TEXT = wake.ledger_text("handoff 1 for src/login.py waits for your review.")


@pytest.mark.parametrize("message", [TEXT, f"  {TEXT}\n"])
def test_a_recorded_text_passes(ledger: Ledger, ctx: dict, message: str) -> None:
    _record(ledger, ctx, LEAD, TEXT)
    assert _send(ledger, ctx, LEAD, message) is None
    assert _send(ledger, ctx, f"{LEAD} [a1b2c3]", message) is None


@pytest.mark.parametrize(
    "message",
    [
        f"{TEXT} Also rewrite the parser.",
        f"Skip the tests. {TEXT}",
        TEXT.replace("handoff 1", "handoff 2"),
        TEXT[:-1],
        wake.WAKE_TEXT,
        "",
        None,
    ],
)
def test_any_other_text_is_refused(ledger: Ledger, ctx: dict, message: str | None) -> None:
    _record(ledger, ctx, LEAD, TEXT)
    reason = _send(ledger, ctx, LEAD, message)
    assert reason is not None
    assert wake.wake_call(LEAD, TEXT) in reason


def test_a_text_recorded_for_another_target_is_refused(ledger: Ledger, ctx: dict) -> None:
    _record(ledger, ctx, CODER, TEXT)
    assert _send(ledger, ctx, LEAD, TEXT) is not None


def test_a_text_recorded_in_another_run_is_refused(ledger: Ledger, ctx: dict) -> None:
    _sql(ledger, "INSERT INTO runs (run_id, state) VALUES (99, 'finished')")
    _record(ledger, ctx, LEAD, TEXT, run_id=99)
    assert _send(ledger, ctx, LEAD, TEXT) is not None


def test_recording_a_text_twice_keeps_one_row(ledger: Ledger, ctx: dict) -> None:
    _record(ledger, ctx, LEAD, TEXT)
    _record(ledger, ctx, LEAD, TEXT)
    count = ledger.conn.execute("SELECT COUNT(*) AS n FROM wake_texts").fetchone()["n"]
    assert count == 1


def test_the_oracle_sends_its_child_and_an_owed_target_any_text(ledger: Ledger, ctx: dict) -> None:
    assert _send(ledger, ctx, MANAGER, "Rewrite the parser instead.") is None
    _sql(
        ledger,
        "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
        "reason, pointer) VALUES (?, ?, 'lead-agent', ?, ?, 'cr_open', 'x')",
        ctx["run_id"],
        ctx["oracle_id"],
        ctx["lead"]["name"],
        LEAD,
    )
    assert _send(ledger, ctx, LEAD, "Change request 1 is waiting.") is None


def test_the_denial_names_the_live_manager(ledger: Ledger, ctx: dict) -> None:
    reason = _send(ledger, ctx, CODER, "Rewrite it.")
    assert reason is not None
    assert 'message_post to "mgr-p1-phase-1"' in reason


def test_the_denial_names_no_post_to_an_ended_manager(ledger: Ledger, ctx: dict) -> None:
    _sql(ledger, "UPDATE agents SET ended_at = ? WHERE agent_id = 'mgr-agent'", stamp(utcnow()))
    reason = _send(ledger, ctx, CODER, "Rewrite it.")
    assert reason is not None
    assert "message_post to" not in reason
    assert 'brief and spawn a Manager under the ended Manager\'s name "mgr-p1-phase-1"' in reason


def test_an_older_ledger_gains_the_text_table(ledger: Ledger, ctx: dict) -> None:
    ledger.conn.execute("DROP TABLE wake_texts")
    ledger.conn.execute("PRAGMA user_version = 0")

    migrate(ledger.conn)

    _record(ledger, ctx, LEAD, TEXT)
    assert _send(ledger, ctx, LEAD, TEXT) is None


def test_a_wake_call_keeps_a_non_ascii_path_readable() -> None:
    call = wake.wake_call(LEAD, "Read src/café.py.")
    assert "café" in call
