from __future__ import annotations

import time
from datetime import timedelta

import pytest
from test_rekey import MovingClaude, claude
from test_sessions import Ctx, _bootstrap, host

from swarm_ledger.clock import utcnow
from swarm_ledger.db import NOW, migrate, write_tx
from swarm_ledger.hooks import events
from swarm_ledger.ledger import Ledger

__all__ = ["claude", "host"]

POINTER = "Message 1 from lead-p1-module-1 is waiting in the ledger; read it with message_inbox."


def _tick() -> None:
    time.sleep(0.05)


def _owe_the_manager(ledger: Ledger, claude: MovingClaude) -> tuple[Ctx, list[int]]:
    ctx = _bootstrap(ledger, claude)
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")
    owed = ledger.owed_wakeups(ctx.lead[1])
    assert [w["pointer"] for w in owed] == [POINTER]
    ids = [w["wakeup_id"] for w in owed]
    return ctx, ids


def _stop(ledger: Ledger, ctx: Ctx) -> None:
    events.handle_session_end(ledger, {"session_id": ctx.manager[1]})
    _tick()


def _pay_by_mod(ledger: Ledger, ctx: Ctx, ids: list[int]) -> None:
    events.handle_wake_sent(ledger, {"session_id": ctx.lead[1], "wakeup_ids": ids})


def _pay_by_send_message(ledger: Ledger, ctx: Ctx, ids: list[int]) -> None:
    del ids
    events.handle_post_any(
        ledger,
        {
            "session_id": ctx.lead[1],
            "tool_name": "SendMessage",
            "tool_input": {"to": _session_name(ledger, ctx.manager[1])},
        },
    )


def _session_name(ledger: Ledger, agent_id: str) -> str:
    row = ledger.conn.execute(
        "SELECT session_name FROM agents WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    return row["session_name"]


def _next_pass(ledger: Ledger, claude: MovingClaude, ctx: Ctx) -> list[dict]:
    claude.stop_session(ctx.manager[1])
    ledger.mark_parked(claude.listing, utcnow() + timedelta(minutes=5), 0)
    return ledger.resume_parked()


@pytest.mark.parametrize("pay", [_pay_by_mod, _pay_by_send_message])
def test_a_wake_up_sent_after_a_stop_the_listing_has_not_shown_yet_is_resent(
    ledger: Ledger, claude: MovingClaude, pay
) -> None:
    ctx, ids = _owe_the_manager(ledger, claude)
    _stop(ledger, ctx)
    answer = events.handle_owed(ledger, {"session_id": ctx.lead[1]})
    assert answer is not None
    assert [w["wakeup_ids"] for w in answer["wakeups"]] == [ids]
    pay(ledger, ctx, answer["wakeups"][0]["wakeup_ids"])
    assert ledger.owed_wakeups(ctx.lead[1]) == []

    resumed = _next_pass(ledger, claude, ctx)

    assert [r["session_id"] for r in resumed] == claude.resumed
    assert len(claude.resumed) == 1
    assert POINTER in resumed[0]["message"]
    assert resumed[0]["wakeups_sent"] == 1
    assert ledger.owed_wakeups(ctx.lead[1]) == []


def test_a_wake_up_sent_after_the_agent_was_parked_is_resent(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx, ids = _owe_the_manager(ledger, claude)
    _stop(ledger, ctx)
    claude.stop_session(ctx.manager[1])
    ledger.mark_parked(claude.listing, utcnow() + timedelta(minutes=5), 0)
    _pay_by_mod(ledger, ctx, ids)

    ledger.mark_parked(claude.listing, utcnow() + timedelta(minutes=5), 0)

    assert [r["wakeups_sent"] for r in ledger.resume_parked()] == [1]


def test_agent_resume_carries_a_wake_up_sent_to_a_stopped_session(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx, ids = _owe_the_manager(ledger, claude)
    _stop(ledger, ctx)
    _pay_by_mod(ledger, ctx, ids)
    claude.stop_session(ctx.manager[1])

    result = ledger.agent_resume(*ctx.lead, "mgr-p1-phase-1")

    assert result["wakeups_sent"] == 1
    assert POINTER in result["message"]


def test_a_wake_up_the_target_ran_a_hook_after_is_not_sent_again(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx, ids = _owe_the_manager(ledger, claude)
    _pay_by_mod(ledger, ctx, ids)
    _tick()
    _stop(ledger, ctx)

    assert _next_pass(ledger, claude, ctx) == []
    assert claude.resumed == []


def test_a_wake_up_settled_without_a_send_is_not_owed_again(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx, ids = _owe_the_manager(ledger, claude)
    _stop(ledger, ctx)
    with write_tx(ledger.conn) as conn:
        conn.execute(f"UPDATE wakeups SET sent_at = {NOW} WHERE wakeup_id = ?", ids)

    assert _next_pass(ledger, claude, ctx) == []
    assert claude.resumed == []


def test_one_send_is_owed_again_only_once(ledger: Ledger, claude: MovingClaude) -> None:
    ctx, ids = _owe_the_manager(ledger, claude)
    _stop(ledger, ctx)
    _pay_by_mod(ledger, ctx, ids)
    resumed = _next_pass(ledger, claude, ctx)
    new_id = resumed[0]["session_id"]
    _tick()

    claude.stop_session(new_id)
    ledger.mark_parked(claude.listing, utcnow() + timedelta(minutes=10), 0)

    assert ledger.resume_parked() == []
    assert len(claude.resumed) == 1


def test_an_older_ledger_gains_the_send_column(ledger: Ledger) -> None:
    ledger.conn.execute("ALTER TABLE wakeups DROP COLUMN paid_by_send")
    ledger.conn.execute("PRAGMA user_version = 0")

    migrate(ledger.conn)

    columns = {row["name"] for row in ledger.conn.execute("PRAGMA table_info(wakeups)")}
    assert "paid_by_send" in columns
