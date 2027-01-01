from __future__ import annotations

import pytest
from helpers import all_applicable, as_session, spawn_coder
from test_hooks import _bootstrap, host

from swarm_ledger.db import connect, migrate, write_tx
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger

pytestmark = pytest.mark.usefixtures("claude_sessions")
__all__ = ["host"]

LEAD = ("lead-p1-module-1", "lead-agent")
MANAGER = ("mgr-p1-phase-1", "mgr-agent")


def _team(ledger: Ledger, coders: int = 3) -> tuple[dict, list[tuple[str, str]]]:
    ctx = _bootstrap(ledger)
    for agent_id in ("lead-agent", "mgr-agent"):
        as_session(ledger, agent_id, f"host-r1-{agent_id}")
        ledger.mod_session(agent_id)
    team = []
    for n in range(1, coders + 1):
        name = f"coder-p1-module-1-{n}"
        coder = spawn_coder(ledger, ctx, name, f"src/c{n}.py", f"tests/test_c{n}.py")
        as_session(ledger, coder["agent_id"], f"host-r1-{name}")
        ledger.mod_session(coder["agent_id"])
        team.append((name, coder["agent_id"]))
    ledger.agent_idle(LEAD[1], "stop")
    return ctx, team


def _test_run(ledger: Ledger, run_id: int, agent_id: str, output: str = "SECRET-OUTPUT") -> int:
    with write_tx(ledger.conn) as conn:
        cur = conn.execute(
            "INSERT INTO test_runs (run_id, agent_id, scope, target, command, exit_code, "
            "passed, failed, skipped, errors, output) "
            "VALUES (?, ?, 'file', 'tests/test_c1.py', 'pytest', 0, 4, 0, 0, 0, ?)",
            (run_id, agent_id, output),
        )
    return int(cur.lastrowid or 0)


def _done(ledger: Ledger, ctx: dict, coder: tuple[str, str], body: str = "done") -> dict:
    run = _test_run(ledger, ctx["run_id"], coder[1])
    return ledger.message_post(*coder, LEAD[0], body, "done", [f"run:{run}"])


def _finish(ledger: Ledger, coder: tuple[str, str]) -> None:
    ledger.agent_idle(coder[1], "stop")


def _wakes(ledger: Ledger, reader: str, senders: list[tuple[str, str]]) -> list[dict]:
    taken = ledger.take_self_wakeups(reader)
    paid = [w for _, sender in senders for w in ledger.owed_wakeups(sender)]
    return ([taken[0]] if taken else []) + paid


def _age(ledger: Ledger, minutes: int) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE wakeups SET created_at = "
            f"strftime('%Y-%m-%dT%H:%M:%fZ','now','-{minutes} minutes')"
        )


# -- records -------------------------------------------------------------------------------------


def test_the_inbox_returns_a_runs_counts_without_its_output(ledger: Ledger) -> None:
    ctx, [coder] = _team(ledger, 1)
    run = _test_run(ledger, ctx["run_id"], coder[1])
    ledger.message_post(*coder, LEAD[0], "c1 done", "done", [f"run:{run}"])

    [message] = ledger.message_inbox(*LEAD)["messages"]

    assert message["type"] == "done"
    assert message["records"] == [
        {
            "record": f"run:{run}",
            "scope": "file",
            "target": "tests/test_c1.py",
            "ok": True,
            "passed": 4,
            "failed": 0,
            "skipped": 0,
            "errors": 0,
        }
    ]
    assert "SECRET-OUTPUT" not in repr(message)


def test_the_mods_inbox_delivery_carries_the_facts(ledger: Ledger) -> None:
    ctx, [coder] = _team(ledger, 1)
    _done(ledger, ctx, coder)

    taken = events.handle_inbox_take(ledger, {"session_id": LEAD[1]})

    assert taken is not None
    assert taken["messages"][0]["records"][0]["passed"] == 4


def test_the_inbox_returns_file_handoff_and_issue_facts(ledger: Ledger) -> None:
    ctx, [coder] = _team(ledger, 1)
    run = _test_run(ledger, ctx["run_id"], coder[1])
    file_id = ledger.who_owns("src/c1.py")["file"]["file_id"]
    with write_tx(ledger.conn) as conn:
        handoff = conn.execute(
            "INSERT INTO handoffs (file_id, agent_id, test_run_id, state) "
            "VALUES (?, ?, ?, 'submitted')",
            (file_id, coder[1], run),
        ).lastrowid
        issue = conn.execute(
            "INSERT INTO issues (run_id, file_id, title, state) VALUES (?, ?, 'Leaks', 'open')",
            (ctx["run_id"], file_id),
        ).lastrowid
    ledger.message_post(
        *coder,
        LEAD[0],
        "look",
        "question",
        ["file:src/c1.py", f"handoff:{handoff}", f"issue:{issue}"],
    )

    [message] = ledger.message_inbox(*LEAD)["messages"]

    facts = {f["record"]: f for f in message["records"]}
    assert facts[f"file:{file_id}"] == {
        "record": f"file:{file_id}",
        "path": "src/c1.py",
        "state": ledger.who_owns("src/c1.py")["file"]["state"],
        "owner": coder[0],
    }
    assert facts[f"handoff:{handoff}"]["path"] == "src/c1.py"
    assert facts[f"handoff:{handoff}"]["state"] == "submitted"
    assert facts[f"handoff:{handoff}"]["run"]["passed"] == 4
    assert facts[f"issue:{issue}"]["title"] == "Leaks"
    assert facts[f"issue:{issue}"]["state"] == "open"


def test_a_self_review_issue_stays_hidden_from_a_lead_that_has_not_scored(
    ledger: Ledger,
) -> None:
    ctx, [coder] = _team(ledger, 1)
    file_id = ledger.who_owns("src/c1.py")["file"]["file_id"]
    assert all_applicable()
    with write_tx(ledger.conn) as conn:
        issue = conn.execute(
            "INSERT INTO issues (run_id, file_id, opened_by_agent_id, title, state, dimension, "
            "criterion) VALUES (?, ?, ?, 'Self-found', 'open', 'd', 'c')",
            (ctx["run_id"], file_id, coder[1]),
        ).lastrowid
    ledger.message_post(*coder, LEAD[0], "see", "question", [f"issue:{issue}"])

    [message] = ledger.message_inbox(*LEAD)["messages"]

    assert "Self-found" not in repr(message["records"])


@pytest.mark.parametrize(
    "record",
    ["run:999", "handoff:999", "issue:999", "file:999", "file:src/nope.py", "draft:1", "7"],
)
def test_a_record_outside_the_run_is_refused(ledger: Ledger, record: str) -> None:
    _, [coder] = _team(ledger, 1)
    with pytest.raises(LedgerError, match="record"):
        ledger.message_post(*coder, LEAD[0], "x", "question", [record])


def test_a_record_of_an_earlier_run_is_refused(ledger: Ledger) -> None:
    ctx, [coder] = _team(ledger, 1)
    with write_tx(ledger.conn) as conn:
        other = conn.execute("INSERT INTO runs (state) VALUES ('finished')").lastrowid
    run = _test_run(ledger, int(other or 0), coder[1])
    assert other != ctx["run_id"]
    with pytest.raises(LedgerError, match="record"):
        ledger.message_post(*coder, LEAD[0], "x", "done", [f"run:{run}"])


# -- types and refusals --------------------------------------------------------------------------


def test_an_unknown_type_is_refused(ledger: Ledger) -> None:
    _, [coder] = _team(ledger, 1)
    with pytest.raises(LedgerError, match="blocked, question, done, change"):
        ledger.message_post(*coder, LEAD[0], "x", "note")


def test_done_needs_a_record(ledger: Ledger) -> None:
    _, [coder] = _team(ledger, 1)
    with pytest.raises(LedgerError, match="done.*record"):
        ledger.message_post(*coder, LEAD[0], "x", "done")


def test_a_second_unread_message_about_the_same_records_is_refused(ledger: Ledger) -> None:
    ctx, [coder] = _team(ledger, 1)
    run = _test_run(ledger, ctx["run_id"], coder[1])
    records = [f"run:{run}", "file:src/c1.py"]
    ledger.message_post(*coder, LEAD[0], "one", "done", records)

    with pytest.raises(LedgerError, match="unread"):
        ledger.message_post(*coder, LEAD[0], "two", "done", list(reversed(records)))

    ledger.message_post(*coder, LEAD[0], "other type", "question", records)
    ledger.message_post(*coder, LEAD[0], "other records", "done", [f"run:{run}"])
    ledger.message_inbox(*LEAD)
    ledger.message_post(*coder, LEAD[0], "after reading", "done", records)


def test_without_records_only_the_same_text_is_refused(ledger: Ledger) -> None:
    _, [coder] = _team(ledger, 1)
    ledger.message_post(*coder, LEAD[0], "which option?", "question")
    ledger.message_post(*coder, LEAD[0], "and which file?", "question")
    with pytest.raises(LedgerError, match="unread"):
        ledger.message_post(*coder, LEAD[0], "which option?", "question")


# -- held delivery -------------------------------------------------------------------------------


def test_three_finished_coders_give_their_lead_one_wake_up(ledger: Ledger) -> None:
    ctx, team = _team(ledger)
    first = _done(ledger, ctx, team[0])
    assert "holds this wake-up" in first["next"]
    _finish(ledger, team[0])
    _done(ledger, ctx, team[1])
    _finish(ledger, team[1])
    assert _wakes(ledger, LEAD[1], team) == []

    _done(ledger, ctx, team[2])
    _finish(ledger, team[2])

    [wake] = _wakes(ledger, LEAD[1], team)
    assert wake["to_agent_id"] == LEAD[1]
    assert len(ledger.message_inbox(*LEAD)["messages"]) == 3
    events.handle_wake_sent(ledger, {"session_id": team[2][1], "wakeup_ids": [wake["wakeup_id"]]})
    assert _wakes(ledger, LEAD[1], team) == []


def test_three_handoffs_give_their_lead_one_wake_up(ledger: Ledger) -> None:
    ctx, team = _team(ledger)
    lead_row = ledger.conn.execute("SELECT * FROM agents WHERE agent_id = ?", (LEAD[1],))
    assert lead_row.fetchone() is not None
    for n, coder in enumerate(team, 1):
        with write_tx(ledger.conn) as conn:
            conn.execute("UPDATE agents SET state = 'handed_up' WHERE agent_id = ?", (coder[1],))
            file_id = conn.execute(
                "SELECT file_id FROM files WHERE path = ?", (f"src/c{n}.py",)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO handoffs (file_id, agent_id, state) VALUES (?, ?, 'submitted')",
                (file_id, coder[1]),
            )
            caller = _caller(conn, coder)
            ledger._owe_wakeup(
                conn, caller, LEAD[1], "handoff_submit", f"Handoff {n} waits.", holdable=True
            )
        if n < 3:
            assert _wakes(ledger, LEAD[1], team) == []

    [wake] = _wakes(ledger, LEAD[1], team)
    assert "Handoff 1 waits." in wake["pointer"]
    assert "Handoff 2 waits." in wake["pointer"]
    assert "Handoff 3 waits." in wake["pointer"]


def _caller(conn, coder: tuple[str, str]):
    from swarm_ledger.identity import resolve

    return resolve(conn, *coder)


def test_a_held_wake_up_releases_when_the_other_coders_stop_without_a_message(
    ledger: Ledger,
) -> None:
    ctx, team = _team(ledger)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])
    _finish(ledger, team[1])
    assert _wakes(ledger, LEAD[1], team) == []

    _finish(ledger, team[2])

    [wake] = _wakes(ledger, LEAD[1], team)
    assert wake["to_agent_id"] == LEAD[1]
    assert _wakes(ledger, LEAD[1], team) == []


@pytest.mark.parametrize("stalled", ["parked", "file_wait", "permission", "ended"])
def test_a_child_that_does_not_work_holds_nothing(ledger: Ledger, stalled: str) -> None:
    ctx, team = _team(ledger, 2)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])
    other = team[1][1]
    with write_tx(ledger.conn) as conn:
        if stalled == "parked":
            conn.execute("UPDATE agents SET state = 'parked' WHERE agent_id = ?", (other,))
        elif stalled == "file_wait":
            conn.execute(
                "INSERT INTO file_waits (run_id, agent_id, path, reason) VALUES (?, ?, 'a', 'b')",
                (ctx["run_id"], other),
            )
        elif stalled == "permission":
            conn.execute(
                "INSERT INTO permission_requests (run_id, agent_id, tool, summary, expires_at) "
                "VALUES (?, ?, 'Bash', 's', '2999-01-01T00:00:00.000Z')",
                (ctx["run_id"], other),
            )
        else:
            conn.execute(
                "UPDATE agents SET ended_at = '2026-01-01T00:00:00.000Z' WHERE agent_id = ?",
                (other,),
            )

    assert len(_wakes(ledger, LEAD[1], team[:1])) == 1


def test_a_returned_coder_counts_as_working(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE agents SET state = 'handed_up' WHERE agent_id = ?", (team[1][1],))
        conn.execute("UPDATE files SET state = 'returned' WHERE path = 'src/c2.py'")
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])

    assert _wakes(ledger, LEAD[1], team) == []


def test_a_held_wake_up_releases_after_30_minutes(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])
    _age(ledger, 29)
    assert _wakes(ledger, LEAD[1], team) == []

    _age(ledger, 31)

    assert len(_wakes(ledger, LEAD[1], team)) == 1


@pytest.mark.parametrize("kind", ["blocked", "question", "change"])
def test_an_urgent_message_wakes_at_once_and_takes_the_held_ones_along(
    ledger: Ledger, kind: str
) -> None:
    ctx, team = _team(ledger)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])

    posted = ledger.message_post(*team[1], LEAD[0], "help", kind)

    assert "holds this wake-up" not in posted["next"]
    assert len(ledger.owed_wakeups(team[1][1])) == 1
    _finish(ledger, team[1])
    _finish(ledger, team[2])
    assert len(_wakes(ledger, LEAD[1], team)) == 1


def test_reading_the_inbox_settles_the_held_wake_ups(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])

    ledger.message_inbox(*LEAD)
    _finish(ledger, team[1])

    assert _wakes(ledger, LEAD[1], team) == []


def test_a_held_handoff_wake_up_drops_once_the_handoff_is_decided(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE agents SET state = 'handed_up' WHERE agent_id = ?", (team[0][1],))
        ledger._owe_wakeup(
            conn,
            _caller(conn, team[0]),
            LEAD[1],
            "handoff_submit",
            "Handoff 1 waits.",
            holdable=True,
        )
    _finish(ledger, team[1])

    assert _wakes(ledger, LEAD[1], team) == []


def test_the_recipients_stop_hook_takes_no_released_wake_up_twice(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])
    _finish(ledger, team[1])
    ledger.agent_active(LEAD[1], "test")
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE agents SET state = 'working' WHERE agent_id = ?", (LEAD[1],))

    assert ledger.take_self_wakeups(LEAD[1]) == []
    ledger.message_inbox(*LEAD)
    ledger.agent_idle(LEAD[1], "stop")

    assert ledger.take_self_wakeups(LEAD[1]) == []


def test_a_reader_with_no_mod_gets_the_released_wake_up_from_its_sender(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    with write_tx(ledger.conn) as conn:
        conn.execute("DELETE FROM mod_sessions WHERE session_id = ?", (LEAD[1],))
    _done(ledger, ctx, team[0])
    assert ledger.owed_wakeups(team[0][1]) == []
    _finish(ledger, team[0])
    _finish(ledger, team[1])
    ledger.release_held()

    assert len(ledger.owed_wakeups(team[0][1])) == 1


def test_a_test_run_wake_up_is_never_held_and_carries_the_held_ones(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 2)
    _done(ledger, ctx, team[0])
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE agents SET state = 'idle' WHERE agent_id = ?", (LEAD[1],))
        conn.execute(
            "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
            "reason, pointer) VALUES (?, ?, ?, ?, 's', 'test_run', 'Run 9 ended.')",
            (ctx["run_id"], LEAD[1], LEAD[1], LEAD[0]),
        )

    taken = ledger.take_self_wakeups(LEAD[1])

    assert [w["reason"] for w in taken] == ["message_post", "test_run"]
    _finish(ledger, team[0])
    _finish(ledger, team[1])
    assert _wakes(ledger, LEAD[1], team) == []


def test_the_watchdog_does_not_chase_a_held_wake_up(ledger: Ledger) -> None:
    from swarm_ledger import watchdog
    from swarm_ledger.clock import utcnow

    ctx, team = _team(ledger, 2)
    _done(ledger, ctx, team[0])
    _finish(ledger, team[0])
    _age(ledger, 20)
    agents = [dict(r) for r in ledger.conn.execute("SELECT * FROM agents")]

    def chased() -> list:
        return watchdog._unsent_findings(
            ledger.conn, ctx["run_id"], agents, {}, utcnow(), ledger.settings.watchdog
        )

    assert chased() == []
    _finish(ledger, team[1])
    ledger.release_held()
    assert chased() == []


def test_an_older_ledger_gains_the_typed_message_columns(ledger: Ledger) -> None:
    for table, column in (
        ("messages", "type"),
        ("messages", "records_json"),
        ("wakeups", "hold"),
        ("wakeups", "released_at"),
    ):
        ledger.conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    ledger.conn.execute("PRAGMA user_version = 0")

    migrate(ledger.conn)

    messages = {row["name"] for row in ledger.conn.execute("PRAGMA table_info(messages)")}
    wakeups = {row["name"] for row in ledger.conn.execute("PRAGMA table_info(wakeups)")}
    assert {"type", "records_json"} <= messages
    assert {"hold", "released_at"} <= wakeups


def test_a_stamp_left_by_a_server_without_the_new_columns_still_migrates(ledger: Ledger) -> None:
    import zlib

    from swarm_ledger import db

    ledger.conn.execute("ALTER TABLE wakeups DROP COLUMN hold")
    script = db._SCHEMA_PATH.read_text(encoding="utf-8")
    ledger.conn.execute(f"PRAGMA user_version = {zlib.crc32(script.encode()) & 0x7FFFFFFF}")

    connect(ledger.db_path).close()

    assert "hold" in {row["name"] for row in ledger.conn.execute("PRAGMA table_info(wakeups)")}


def test_the_oracle_takes_a_released_wake_up_although_its_state_stays_working(
    ledger: Ledger,
) -> None:
    ctx = _bootstrap(ledger)
    oracle = ctx["oracle_id"]
    as_session(ledger, oracle, "host-r1-oracle")
    ledger.mod_session(oracle)
    run = _test_run(ledger, ctx["run_id"], MANAGER[1])
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO agents (agent_id, name, role, parent_agent_id, run_id, state) "
            "VALUES ('mgr2', 'mgr-2', 'manager', ?, ?, 'working')",
            (oracle, ctx["run_id"]),
        )
    ledger.message_post(*MANAGER, "oracle", "phase done", "done", [f"run:{run}"])
    assert ledger.take_self_wakeups(oracle) == []
    ledger.agent_idle("mgr2", "stop")
    ledger.agent_idle(MANAGER[1], "stop")
    ledger.agent_idle(LEAD[1], "stop")

    assert len(ledger.take_self_wakeups(oracle)) == 1


def test_a_managers_wake_up_waits_while_a_coder_below_its_leads_works(ledger: Ledger) -> None:
    ctx, team = _team(ledger, 1)
    ledger.agent_idle("mgr-agent", "stop")

    posted = ledger.message_post(*LEAD, "mgr-p1-phase-1", "done", "done", ["file:src/c1.py"])

    assert "holds this wake-up" in posted["next"]
    ledger.release_held()
    assert _wakes(ledger, "mgr-agent", [LEAD]) == []

    _finish(ledger, team[0])

    assert len(_wakes(ledger, "mgr-agent", [LEAD])) == 1
