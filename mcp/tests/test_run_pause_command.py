from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from helpers import bootstrap_module

from swarm_ledger import env, pause, pauses, resume, serve, sessions, stop, watch
from swarm_ledger.clock import utcnow
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.watchdog import MONITOR_CALL

LAUNCHER = Path(__file__).resolve().parents[1] / "launch" / "ledger.py"

pytestmark = pytest.mark.usefixtures("claude_sessions", "os_notifications")


@pytest.fixture(autouse=True)
def _ledger_db(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(env.DB_PATH_VAR, str(ledger.repo_root / ".sentinel-swarm" / "ledger.db"))


@pytest.fixture
def started_servers(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    started: list[Path] = []

    def fake_ensure(root: Path, **options: object) -> str:
        assert options == {"replace_active": True}
        started.append(root)
        return "http://127.0.0.1:1234/mcp"

    monkeypatch.setattr(serve, "ensure_server", fake_ensure)
    return started


def _run(ledger: Ledger) -> dict:
    return dict(ledger.conn.execute("SELECT * FROM runs").fetchone())


def _pause(ledger: Ledger, *extra: str, reason: str = "I have to leave") -> int:
    return pause.main(["--repo", str(ledger.repo_root), "--reason", reason, *extra])


def test_pause_command_pauses_the_run_and_records_who_paused_it(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = bootstrap_module(ledger)

    assert _pause(ledger, "--sender", "alex") == 0

    run = _run(ledger)
    assert (run["state"], run["pause_check"]) == ("paused", None)
    assert run["paused_at"] is not None
    reason = ledger.pause_reason(run["run_id"])
    assert reason == "I have to leave (paused by alex)"
    event = ledger.conn.execute(
        "SELECT agent_id, from_state FROM agent_events WHERE to_state = 'paused'"
    ).fetchone()
    assert (event["agent_id"], event["from_state"]) == (ctx["oracle_id"], "active")
    printed = json.loads(capsys.readouterr().out)
    assert (printed["state"], printed["reason"]) == ("paused", "I have to leave")


def test_pause_command_defaults_the_sender_to_the_user(ledger: Ledger) -> None:
    bootstrap_module(ledger)

    assert _pause(ledger) == 0

    assert ledger.pause_reason(_run(ledger)["run_id"]) == "I have to leave (paused by the user)"


def test_pause_command_files_a_directive_and_notifies_like_run_pause(
    ledger: Ledger, os_notifications: list[list[str]]
) -> None:
    bootstrap_module(ledger)

    assert _pause(ledger, "--sender", "alex") == 0

    directive = ledger.conn.execute("SELECT * FROM directives").fetchone()
    assert (directive["source"], directive["sender_name"], directive["state"]) == (
        "outside_session",
        "alex",
        "open",
    )
    assert "I have to leave" in directive["body"]
    assert "directive_resolve" in directive["body"]
    notice = ledger.conn.execute("SELECT * FROM notifications").fetchone()
    assert notice["message"] == (
        "Run paused: I have to leave (paused by alex). Say continue or run "
        "/sentinel-swarm:resume to continue it."
    )
    assert (notice["kind"], notice["push_owed"]) == ("warning", 1)
    assert len(os_notifications) == 1


def test_pause_command_ends_the_oracles_watch_listener(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    assert watch.poll(ledger.conn, utcnow())[0] is True

    _pause(ledger)

    assert watch.poll(ledger.conn, utcnow()) == (False, [])


def test_pause_command_refuses_a_paused_run_and_a_missing_run(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _pause(ledger) == 1
    assert "no active run" in capsys.readouterr().err
    bootstrap_module(ledger)
    assert _pause(ledger) == 0
    capsys.readouterr()

    assert _pause(ledger) == 1

    assert "already paused" in capsys.readouterr().err


def test_pause_command_refuses_an_empty_reason(
    ledger: Ledger, capsys: pytest.CaptureFixture[str]
) -> None:
    bootstrap_module(ledger)

    assert _pause(ledger, reason="  ") == 1

    assert "reason" in capsys.readouterr().err
    assert _run(ledger)["state"] == "active"


def test_pause_command_never_starts_or_checks_the_ledger_server(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> str:
        raise AssertionError("pause touched the ledger server")

    monkeypatch.setattr(serve, "ensure_server", refuse)
    bootstrap_module(ledger)

    assert _pause(ledger) == 0


def test_resume_command_clears_the_pause_and_files_a_wake_directive(
    ledger: Ledger,
    capsys: pytest.CaptureFixture[str],
    started_servers: list[Path],
) -> None:
    ctx = bootstrap_module(ledger)
    _pause(ledger)
    capsys.readouterr()

    assert resume.main(["--repo", str(ledger.repo_root), "--sender", "alex"]) == 0

    run = _run(ledger)
    assert (run["state"], run["pause_check"], run["paused_at"]) == ("active", None, None)
    event = ledger.conn.execute(
        "SELECT agent_id, reason FROM agent_events WHERE from_state = 'paused' "
        "AND to_state = 'active'"
    ).fetchone()
    assert event["agent_id"] == ctx["oracle_id"]
    assert "alex" in event["reason"]
    wake = ledger.conn.execute("SELECT * FROM directives WHERE source = 'watchdog'").fetchone()
    assert wake["state"] == "open"
    assert "Arm the watchdog Monitor again" in wake["body"]
    owed = ledger.conn.execute("SELECT * FROM wakeups WHERE sent_at IS NULL").fetchall()
    assert [(w["from_agent_id"], w["to_agent_id"]) for w in owed] == [
        (ctx["oracle_id"], ctx["oracle_id"])
    ]
    answer = events.handle_self_owed(ledger, {"session_id": ctx["oracle_id"]})
    assert answer is not None and answer["poll"] is True
    assert "The run resumed" in answer["text"] and "directive_inbox" in answer["text"]
    assert MONITOR_CALL in answer["text"]
    assert (
        ledger.conn.execute("SELECT COUNT(*) FROM wakeups WHERE sent_at IS NULL").fetchone()[0] == 0
    )
    assert started_servers == [ledger.repo_root.resolve()]
    assert json.loads(capsys.readouterr().out)["state"] == "active"
    keep, lines = watch.poll(ledger.conn, utcnow() + timedelta(seconds=1))
    assert keep is True
    assert any("resumed the run" in line for line in lines)


@pytest.mark.parametrize(("outdated", "runs"), [(True, 1), (False, 0)])
def test_resume_runs_setup_only_after_a_plugin_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outdated: bool, runs: int
) -> None:
    ran: list[Path] = []
    monkeypatch.setattr(resume.setup, "is_outdated", lambda root: outdated)
    monkeypatch.setattr(resume.setup, "refresh", ran.append)

    resume._refresh_setup(tmp_path)

    assert len(ran) == runs


def test_resume_goes_on_when_setup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(root: Path) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(resume.setup, "is_outdated", lambda root: True)
    monkeypatch.setattr(resume.setup, "refresh", fail)

    resume._refresh_setup(tmp_path)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "read-only" in captured.err


def test_resume_command_refuses_a_run_that_is_not_paused(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], started_servers: list[Path]
) -> None:
    assert resume.main(["--repo", str(ledger.repo_root)]) == 1
    assert "no active run" in capsys.readouterr().err
    bootstrap_module(ledger)

    assert resume.main(["--repo", str(ledger.repo_root)]) == 1

    assert "not paused" in capsys.readouterr().err
    assert started_servers == []


def test_resume_command_clears_a_pause_that_names_a_clear_check(
    ledger: Ledger, started_servers: list[Path]
) -> None:
    ctx = bootstrap_module(ledger)
    ledger.run_pause("oracle", ctx["oracle_id"], "config broke", clear_check="config_parses")

    assert resume.main(["--repo", str(ledger.repo_root)]) == 0

    run = _run(ledger)
    assert (run["state"], run["pause_check"]) == ("active", None)


@pytest.mark.parametrize("command", ["pause", "resume", "stop"])
def test_the_launcher_runs_the_pause_commands(command: str) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-S", str(LAUNCHER), command, "--help"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0
    assert f"ledger.py {command}" in done.stdout


def _member(ledger: Ledger, name: str) -> dict:
    row = ledger.conn.execute("SELECT * FROM agents WHERE name = ?", (name,)).fetchone()
    return dict(row)


def _members(ledger: Ledger) -> list[dict]:
    rows = ledger.conn.execute("SELECT * FROM agents WHERE role != 'oracle' ORDER BY name")
    return [dict(row) for row in rows]


@pytest.fixture
def live_sessions(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> dict:
    state: dict = {"stopped": [], "fail": set()}

    def listing(**options: object) -> list[dict]:
        rows = ledger.conn.execute("SELECT agent_id FROM agents WHERE ended_at IS NULL")
        return [
            {
                "id": row["agent_id"][:8] + row["agent_id"][-8:],
                "sessionId": row["agent_id"],
                "kind": "background",
                "status": "stopped" if row["agent_id"] in state["stopped"] else "busy",
            }
            for row in rows
        ]

    def stop_one(bg_id: str) -> None:
        entry = next(e for e in listing() if e["id"] == bg_id)
        if entry["sessionId"] in state["fail"]:
            raise LedgerError("claude stop failed")
        state["stopped"].append(entry["sessionId"])

    monkeypatch.setattr(sessions, "list_sessions", listing)
    monkeypatch.setattr(sessions, "stop", stop_one)
    return state


def _stop(ledger: Ledger) -> int:
    return stop.main(["--repo", str(ledger.repo_root)])


def test_stop_command_pauses_stops_every_session_and_parks_the_members(
    ledger: Ledger, live_sessions: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = bootstrap_module(ledger)

    assert _stop(ledger) == 0

    members = _members(ledger)
    assert members
    assert _run(ledger)["state"] == "paused"
    assert set(live_sessions["stopped"]) == {ctx["oracle_id"], *(m["agent_id"] for m in members)}
    assert live_sessions["stopped"][-1] == ctx["oracle_id"]
    assert {(m["state"], m["park_reason"]) for m in members} == {("parked", pauses.USER_STOPPED)}
    assert json.loads(capsys.readouterr().out)["failed"] == []


def test_stop_command_stops_the_sessions_of_an_already_paused_run(
    ledger: Ledger, live_sessions: dict
) -> None:
    bootstrap_module(ledger)
    _pause(ledger)

    assert _stop(ledger) == 0

    assert live_sessions["stopped"]


def test_stop_command_reports_a_session_it_could_not_stop_and_leaves_it_unparked(
    ledger: Ledger, live_sessions: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    bootstrap_module(ledger)
    survivor = _members(ledger)[0]
    live_sessions["fail"].add(survivor["agent_id"])

    assert _stop(ledger) == 1

    assert _member(ledger, survivor["name"])["park_reason"] is None
    failed = json.loads(capsys.readouterr().out)["failed"]
    assert failed and survivor["name"] in failed[0]


def test_stop_command_needs_a_live_run(ledger: Ledger, live_sessions: dict) -> None:
    assert _stop(ledger) == 1
    assert live_sessions["stopped"] == []


def test_resume_after_stop_brings_each_stopped_member_back(
    ledger: Ledger,
    live_sessions: dict,
    started_servers: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bootstrap_module(ledger)
    ledger.conn.execute("UPDATE agents SET session_name = name")
    ledger.conn.commit()
    _stop(ledger)
    assert ledger.resume_parked() == []

    assert resume.main(["--repo", str(ledger.repo_root)]) == 0

    members = sorted(m["agent_id"] for m in _members(ledger))
    owed = ledger.conn.execute(
        "SELECT to_agent_id FROM wakeups WHERE reason = ? AND sent_at IS NULL",
        (pauses.USER_STOP_WAKE_REASON,),
    ).fetchall()
    assert sorted(w["to_agent_id"] for w in owed) == members
    resumed: list[str] = []

    def fake_resume(target: dict, reason: str) -> dict:
        resumed.append(target["agent_id"])
        return dict(target)

    monkeypatch.setattr(ledger, "resume_agent", fake_resume)
    ledger.resume_parked()
    assert sorted(resumed) == members


def test_stop_command_names_an_interactive_session_it_left_running(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ctx = bootstrap_module(ledger)
    entry = {"sessionId": ctx["oracle_id"], "kind": "interactive", "status": "busy"}
    monkeypatch.setattr(sessions, "list_sessions", lambda **options: [entry])

    assert _stop(ledger) == 0

    stopped = json.loads(capsys.readouterr().out)["stopped"]
    assert stopped == ["oracle: left running, stop it yourself"]


def test_a_paused_run_holds_a_members_wakeups_until_it_resumes(
    ledger: Ledger, started_servers: list[Path]
) -> None:
    ctx = bootstrap_module(ledger)
    member = _members(ledger)[0]
    session = {"session_id": member["agent_id"]}
    _pause(ledger)
    ledger.hold_stop(_run(ledger)["run_id"], member["agent_id"], "Call handoff_submit.")

    held = events.handle_self_owed(ledger, session)
    assert held is not None and held["text"] is None and held["poll"] is True
    assert events.handle_owed(ledger, {"session_id": ctx["oracle_id"]}) == {"wakeups": []}

    resume.main(["--repo", str(ledger.repo_root)])

    released = events.handle_self_owed(ledger, session)
    assert released is not None and "Call handoff_submit." in released["text"]


def test_a_paused_run_lets_a_member_end_its_turn_and_keeps_the_step_it_owes(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    bootstrap_module(ledger)
    member = _members(ledger)[0]
    _pause(ledger)
    monkeypatch.setattr(events, "_owed_steps", lambda *args: ["call handoff_submit"])

    assert events.handle_stop(ledger, {"session_id": member["agent_id"]}) is None

    owed = ledger.conn.execute(
        "SELECT pointer FROM wakeups WHERE reason = ?", (pauses.HELD_STOP_REASON,)
    ).fetchone()
    assert "call handoff_submit" in owed["pointer"]


def test_stop_command_says_the_run_is_paused_when_no_session_could_be_listed(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bootstrap_module(ledger)

    def broken(**options: object) -> list[dict]:
        raise LedgerError("claude agents failed")

    monkeypatch.setattr(sessions, "list_sessions", broken)

    assert _stop(ledger) == 1

    assert "the run is paused" in capsys.readouterr().err
    assert _run(ledger)["state"] == "paused"
