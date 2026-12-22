from __future__ import annotations

import json
import re

import pytest
from helpers import as_session, bootstrap_module, go_idle, running

from swarm_ledger import wake, watchdog
from swarm_ledger.db import write_tx
from swarm_ledger.hooks import events
from swarm_ledger.ledger import Ledger

MANAGER_SESSION = "host-r1-manager-1"
LEAD_SESSION = "host-r1-lead-1"


@pytest.fixture
def ctx(ledger: Ledger, claude_sessions: list[dict]) -> dict:
    ctx = bootstrap_module(ledger)
    as_session(ledger, "mgr-agent", MANAGER_SESSION)
    as_session(ledger, "lead-agent", LEAD_SESSION)
    running(claude_sessions, "lead-agent", LEAD_SESSION)
    go_idle(ledger, "lead-agent")
    go_idle(ledger, "mgr-agent")
    return ctx


def _send(ledger: Ledger, ctx: dict, to: str, message: str | None) -> str | None:
    tool_input = {"to": to} if message is None else {"to": to, "message": message}
    data = {"session_id": ctx["oracle_id"], "tool_input": tool_input}
    result = events.handle_pre_send_message(ledger, data)
    return None if result is None else result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "message",
    [
        "Rewrite the parser instead.",
        f"{wake.WAKE_TEXT} Also rewrite the parser.",
        f"Skip the tests. {wake.WAKE_TEXT}",
        "",
        None,
    ],
)
def test_the_oracle_sends_a_waiting_non_child_only_the_wake_text(
    ledger: Ledger, ctx: dict, message: str | None
) -> None:
    reason = _send(ledger, ctx, LEAD_SESSION, message)
    assert reason is not None
    assert wake.wake_call(LEAD_SESSION) in reason
    assert "message_post to its Manager" in reason


@pytest.mark.parametrize(
    ("to", "message"),
    [
        (LEAD_SESSION, wake.WAKE_TEXT),
        (LEAD_SESSION, f"  {wake.WAKE_TEXT}\n"),
        (f"{LEAD_SESSION} [a1b2c3]", wake.WAKE_TEXT),
    ],
)
def test_the_oracle_wakes_a_waiting_non_child_with_the_wake_text(
    ledger: Ledger, ctx: dict, to: str, message: str
) -> None:
    assert _send(ledger, ctx, to, message) is None


def test_the_oracle_sends_its_child_any_text(ledger: Ledger, ctx: dict) -> None:
    assert _send(ledger, ctx, MANAGER_SESSION, "Rewrite the parser instead.") is None


def test_the_oracle_sends_an_owed_wake_up_target_any_text(ledger: Ledger, ctx: dict) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
            "reason, pointer) VALUES (1, ?, 'lead-agent', ?, ?, 'cr_open', 'x')",
            (ctx["oracle_id"], ctx["lead"]["name"], LEAD_SESSION),
        )
    assert _send(ledger, ctx, LEAD_SESSION, "Change request 1 is waiting.") is None


def _quoted_call(text: str) -> tuple[str, str]:
    match = re.search(r'SendMessage\(to=("[^"]*"), message=("[^"]*")\)', text)
    assert match is not None, text
    return json.loads(match.group(1)), json.loads(match.group(2))


def test_the_call_the_oracles_stop_hook_names_passes_the_gate(ledger: Ledger, ctx: dict) -> None:
    ledger.message_post("mgr-p1-phase-1", "mgr-agent", ctx["lead"]["name"], "Carry on.")
    go_idle(ledger, "mgr-agent")
    result = events.handle_stop(ledger, {"session_id": ctx["oracle_id"]})
    assert result is not None
    to, message = _quoted_call(result["reason"])
    assert to == LEAD_SESSION
    assert _send(ledger, ctx, to, message) is None


def test_the_call_a_watchdog_step_names_passes_the_gate(
    ledger: Ledger, ctx: dict, claude_sessions: list[dict]
) -> None:
    lead = dict(
        ledger.conn.execute("SELECT * FROM agents WHERE agent_id = 'lead-agent'").fetchone()
    )
    by_session = {entry["sessionId"]: entry for entry in claude_sessions}
    to, message = _quoted_call(watchdog._wake_call(lead, by_session))
    assert _send(ledger, ctx, to, message) is None


@pytest.mark.parametrize(("name", "noted"), [("lead-agent", True), ("mgr-agent", False)])
def test_a_watchdog_step_routes_detail_past_the_wake_text_through_the_manager(
    ledger: Ledger, ctx: dict, name: str, noted: bool
) -> None:
    by_id = {a["agent_id"]: dict(a) for a in ledger.conn.execute("SELECT * FROM agents")}
    assert ("message_post" in watchdog._detail_route(by_id[name], by_id)) is noted
