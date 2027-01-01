from __future__ import annotations

from pathlib import Path

import pytest
from helpers import as_session, make_host, settings_text
from test_hooks import _bootstrap, _spawn_coder, host

from swarm_ledger.db import write_tx
from swarm_ledger.hooks import events
from swarm_ledger.ledger import Ledger
from swarm_ledger.settings import load_settings

pytestmark = pytest.mark.usefixtures("claude_sessions")
__all__ = ["host"]

LEAD = ("lead-p1-module-1", "lead-agent")
BIG = 160_000


def _waiting_lead(ledger: Ledger) -> tuple[dict, dict]:
    ctx = _bootstrap(ledger)
    as_session(ledger, LEAD[1], "host-r1-lead")
    coder = _spawn_coder(ledger, ctx, "1", "src/c1.py", "tests/test_c1.py")
    ledger.agent_idle(LEAD[1], "stop")
    _clear_wakeups(ledger)
    return ctx, coder


def _clear_wakeups(ledger: Ledger) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE wakeups SET sent_at = '2026-01-01T00:00:00.000Z'")


def _check(ledger: Ledger, agent_id: str = LEAD[1], tokens: int = BIG) -> dict | None:
    return events.handle_compact_check(ledger, {"session_id": agent_id, "context_tokens": tokens})


def _wake(ledger: Ledger, ctx: dict, sender: str, reader: str, hold: int = 0) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
            "reason, pointer, hold) VALUES (?, ?, ?, 'n', 's', 'message_post', 'p', ?)",
            (ctx["run_id"], sender, reader, hold),
        )


def test_a_waiting_lead_over_the_threshold_compacts(ledger: Ledger) -> None:
    _waiting_lead(ledger)

    answer = _check(ledger)

    assert answer is not None
    assert LEAD[0] in answer["instructions"]
    assert "lead" in answer["instructions"]
    assert "record id" in answer["instructions"]


def test_a_context_under_the_threshold_is_left_alone(ledger: Ledger) -> None:
    _waiting_lead(ledger)

    assert _check(ledger, tokens=149_999) is None


def test_the_threshold_setting_moves_the_trigger_and_zero_turns_it_off(ledger: Ledger) -> None:
    _waiting_lead(ledger)

    ledger.settings.compact_tokens = 10_000
    assert _check(ledger, tokens=12_000) is not None
    ledger.settings.compact_tokens = 0
    assert _check(ledger) is None


def test_a_coder_never_compacts(ledger: Ledger) -> None:
    _, coder = _waiting_lead(ledger)

    assert _check(ledger, coder["agent_id"]) is None


def test_a_session_outside_the_run_never_compacts(ledger: Ledger) -> None:
    _waiting_lead(ledger)

    assert _check(ledger, "someone-else") is None


def test_an_oracle_and_a_manager_waiting_on_a_working_lead_compact(ledger: Ledger) -> None:
    ctx, _ = _waiting_lead(ledger)
    _clear_wakeups(ledger)

    assert _check(ledger, ctx["oracle_id"]) is not None
    assert _check(ledger, ctx["manager"]["agent_id"]) is not None


def test_an_agent_with_nothing_working_below_it_does_not_compact(ledger: Ledger) -> None:
    _, coder = _waiting_lead(ledger)
    ledger.agent_idle(coder["agent_id"], "stop")
    _clear_wakeups(ledger)

    assert _check(ledger) is None


def test_a_child_that_has_not_bound_yet_counts_as_working(ledger: Ledger) -> None:
    _, coder = _waiting_lead(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET state = 'registered' WHERE agent_id = ?", (coder["agent_id"],)
        )

    assert _check(ledger) is not None


@pytest.mark.parametrize("hold", [0, 2])
def test_a_wake_up_about_to_be_delivered_stops_the_compaction(ledger: Ledger, hold: int) -> None:
    ctx, coder = _waiting_lead(ledger)
    _wake(ledger, ctx, coder["agent_id"], LEAD[1], hold)

    assert _check(ledger) is None


def test_a_held_wake_up_does_not_stop_the_compaction(ledger: Ledger) -> None:
    ctx, coder = _waiting_lead(ledger)
    _wake(ledger, ctx, coder["agent_id"], LEAD[1], hold=1)

    assert _check(ledger) is not None


def test_an_open_permission_request_stops_the_compaction(ledger: Ledger) -> None:
    ctx, _ = _waiting_lead(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO permission_requests (run_id, agent_id, tool, summary, expires_at) "
            "VALUES (?, ?, 'Bash', 's', '2999-01-01T00:00:00.000Z')",
            (ctx["run_id"], LEAD[1]),
        )

    assert _check(ledger) is None


def test_a_question_for_the_user_stops_the_oracle(ledger: Ledger) -> None:
    ctx, _ = _waiting_lead(ledger)
    ledger.user_ask("oracle", ctx["oracle_id"], "Which database?")
    _clear_wakeups(ledger)

    assert _check(ledger, ctx["oracle_id"]) is None


def test_its_own_running_test_stops_the_compaction(ledger: Ledger) -> None:
    ctx, _ = _waiting_lead(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO test_runs (run_id, agent_id, scope, state) VALUES (?, ?, 'file', "
            "'running')",
            (ctx["run_id"], LEAD[1]),
        )

    assert _check(ledger) is None


def test_a_compaction_waits_for_the_context_to_grow_before_the_next(ledger: Ledger) -> None:
    _waiting_lead(ledger)
    ledger.settings.compact_tokens = 10_000
    assert _check(ledger, tokens=20_000) is not None
    events.handle_pre_compact(ledger, {"session_id": LEAD[1], "planned": True})

    assert _check(ledger, tokens=30_000) is None
    assert _check(ledger, tokens=79_999) is None
    assert _check(ledger, tokens=80_000) is not None


def test_only_an_unplanned_compaction_counts_as_a_context_overflow(ledger: Ledger) -> None:
    _waiting_lead(ledger)
    count = lambda: ledger.conn.execute(  # noqa: E731
        "SELECT context_overflow_count FROM agents WHERE agent_id = ?", (LEAD[1],)
    ).fetchone()[0]

    events.handle_pre_compact(ledger, {"session_id": LEAD[1], "planned": True})
    assert count() == 0
    events.handle_pre_compact(ledger, {"session_id": LEAD[1]})
    assert count() == 1


def test_a_start_after_a_compaction_restores_the_brief_and_leaves_the_agent_idle(
    ledger: Ledger,
) -> None:
    _waiting_lead(ledger)

    answer = events.handle_session_start(ledger, {"session_id": LEAD[1], "source": "compact"})

    assert answer is not None
    text = answer["hookSpecificOutput"]["additionalContext"]
    assert LEAD[0] in text and "brief_get" in text and "run_status" in text
    state = ledger.conn.execute(
        "SELECT state FROM agents WHERE agent_id = ?", (LEAD[1],)
    ).fetchone()[0]
    assert state == "idle"


def test_a_compacted_oracle_is_told_its_name_and_the_run_status(ledger: Ledger) -> None:
    ctx = _bootstrap(ledger)

    assert events.handle_session_start(ledger, {"session_id": ctx["oracle_id"]}) is None
    answer = events.handle_session_start(
        ledger, {"session_id": ctx["oracle_id"], "source": "compact"}
    )

    assert answer is not None
    text = answer["hookSpecificOutput"]["additionalContext"]
    assert "oracle" in text and "run_status()" in text


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("", 150_000),
        ("compact_tokens:", 150_000),
        ("compact_tokens: 90000", 90_000),
        ("compact_tokens: 90_000", 90_000),
        ("compact_tokens: 0", 0),
        ("compact_tokens: -5", 0),
        ("compact_tokens: lots", 150_000),
    ],
)
def test_the_threshold_is_read_from_the_settings_file(
    tmp_path: Path, line: str, expected: int
) -> None:
    text = settings_text(swaps=[("compact_tokens: 150000\n", f"{line}\n")])
    assert line in text
    repo = make_host(tmp_path / "h", text)

    assert load_settings(repo).compact_tokens == expected
