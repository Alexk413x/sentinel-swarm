from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Literal, cast

import pytest
from helpers import (
    as_session,
    bootstrap_module,
    make_host,
    settings_text,
    spawn_coder,
    untimed,
)

from swarm_ledger import review, setup, testing, testrun
from swarm_ledger.clock import stamp, utcnow
from swarm_ledger.db import write_tx
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.settings import load_settings
from swarm_ledger.watchdog import scan

_PYTHON = f'"{sys.executable}"' if " " in sys.executable else sys.executable
_PASS = f"{_PYTHON} -c \"print('3 passed')\" {{target}}"
_CODER = "coder-p1-module-1-good"

pytestmark = pytest.mark.usefixtures("claude_sessions")


def _git_repo(root: Path) -> None:
    for args in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A"],
        ["-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _host(
    tmp_path: Path, full_target: str = "", swaps: list[tuple[str, str]] | None = None
) -> Path:
    text = settings_text(test_command=_PASS, swaps=swaps or [])
    if full_target:
        text = text.replace("full_target:\n", f"full_target: {full_target}\n")
    root = make_host(tmp_path / "host", text)
    (root / "pkg").mkdir()
    (root / "pkg" / "good.py").write_text("X = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_good.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    _git_repo(root)
    return root


def _ledger(root: Path) -> Ledger:
    return Ledger(root, db_path=root / ".sentinel-swarm" / "ledger.db")


def _hold_runs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    started: list[int] = []

    def launch(root: Path, db_path: Path, test_run_id: int) -> int:
        started.append(test_run_id)
        return os.getpid()

    monkeypatch.setattr(testrun, "launcher", launch)
    monkeypatch.setattr(review, "INLINE_WAIT_S", 0.0)
    return started


def _coder(ledger: Ledger) -> tuple[dict, dict]:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, _CODER, "pkg/good.py", "tests/test_good.py")
    as_session(ledger, coder["agent_id"], _CODER)
    return ctx, coder


def _row(ledger: Ledger, test_run_id: int) -> dict:
    return dict(
        ledger.conn.execute(
            "SELECT * FROM test_runs WHERE test_run_id = ?", (test_run_id,)
        ).fetchone()
    )


# -- settings ---------------------------------------------------------------------


def test_the_test_settings_load_from_the_settings_file(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(
            test_command="pytest -q {target}",
            full_target="tests",
            swaps=[
                ("test_timeout_s: 600", "test_timeout_s: 1800"),
                ("  full:\n", "  full: pytest -q -n 4 {target}\n  bogus: x\n"),
                ("allowed_skips: []", 'allowed_skips: ["CORPUS is unset"]'),
                ("slow_tests: []", "slow_tests: [tests/bench]"),
            ],
        ),
    )
    settings = load_settings(root)
    assert settings.test_timeout_s == 1800
    assert settings.full_target == "tests"
    assert settings.test_command_by_scope == {"full": "pytest -q -n 4 {target}"}
    assert settings.test_template("full") == "pytest -q -n 4 {target}"
    assert settings.test_template("file") == "pytest -q {target}"
    assert settings.allowed_skips == ["CORPUS is unset"]
    assert settings.slow_tests == ["tests/bench"]


def test_a_bad_test_timeout_reads_as_the_default(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host", settings_text(swaps=[("test_timeout_s: 600", "test_timeout_s: -3")])
    )
    assert load_settings(root).test_timeout_s == 600


# -- commands and counts --------------------------------------------------------------


def test_slow_tests_are_deselected_from_a_pytest_command_unless_asked_for() -> None:
    command = testing.build_command("python -m pytest -q {target}", "tests", ["tests/bench"])
    assert command == "python -m pytest -q tests --deselect tests/bench"
    assert testing.build_command("pytest {target}", "tests", ["b"], include_slow=True) == (
        "pytest tests"
    )
    assert testing.build_command("go test {target}", "./...", ["b"]) == "go test ./..."


def test_collect_only_applies_to_pytest_alone() -> None:
    assert testing.collect_only_command("pytest -q tests") == "pytest -q tests --collect-only -q"
    assert testing.collect_only_command("npx jest x") is None


def test_a_skip_named_in_allowed_skips_counts_as_clean() -> None:
    output = "SKIPPED [1] tests/test_bench.py:12: CORPUS is unset\n3 passed, 1 skipped in 0.1s\n"
    run = testing.Executed(exit_code=0, output=output, duration_ms=5, timed_out=False)
    allowed = testing.result_of("pytest", run, ["CORPUS is unset"])
    assert (allowed.ok, allowed.allowed_skipped) == (True, 1)
    other = testing.result_of("pytest", run, ["something else"])
    assert (other.ok, other.reason) == (False, "1 skipped")
    assert testing.result_of("pytest", run).ok is False


def test_a_verbose_skip_line_matches_too() -> None:
    output = "tests/test_b.py::test_corpus SKIPPED (CORPUS is unset)\n2 passed, 1 skipped\n"
    assert testing.count_allowed_skips(output, ["CORPUS"], 1) == 1


def test_execute_kills_the_process_tree_at_the_timeout(tmp_path: Path) -> None:
    command = f"{_PYTHON} -c \"import time; print('started', flush=True); time.sleep(30)\""
    ran = testing.execute(command, tmp_path, 1, tmp_path / "run.log")
    assert ran.timed_out is True
    assert ran.exit_code == -1
    assert "started" in ran.output
    assert ran.duration_ms < 25_000


# -- the asynchronous run ---------------------------------------------------------------


def test_a_long_run_returns_running_and_records_when_its_runner_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)

    first = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    assert first["state"] == "running"
    assert first["ok"] is False and first["reason"] == "still running"
    assert "End your turn" in first["next"]
    assert started == [first["test_run_id"]]
    row = _row(ledger, first["test_run_id"])
    assert (row["runner_pid"], row["timeout_s"]) == (os.getpid(), 600)

    again = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    assert again["test_run_id"] == first["test_run_id"]
    assert started == [first["test_run_id"]]

    testrun.run(ledger.repo_root, ledger.db_path, first["test_run_id"])
    done = ledger.test_run_get(_CODER, coder["agent_id"], first["test_run_id"])
    assert (done["state"], done["passed"], done["ok"]) == ("done", 3, True)

    assert ledger.owed_wakeups(coder["agent_id"]) == []
    owed = ledger.take_self_wakeups(coder["agent_id"])
    assert [w["reason"] for w in owed] == ["test_run"]
    assert (
        f"Test run {first['test_run_id']} (file tests/test_good.py) is recorded, passed"
        in (owed[0]["pointer"])
    )
    assert ledger.take_self_wakeups(coder["agent_id"]) == []


def test_a_run_that_ends_inside_the_wait_comes_back_and_owes_nothing(
    tmp_path: Path,
) -> None:
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    result = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    assert (result["state"], result["ok"], result["passed"]) == ("done", True, 3)
    assert ledger.take_self_wakeups(coder["agent_id"]) == []


def test_handoff_submit_refuses_while_its_test_run_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    with pytest.raises(LedgerError, match="still running"):
        ledger.handoff_submit(_CODER, coder["agent_id"], coder["file_id"], [], [])


def test_the_test_timeout_setting_bounds_the_runner(tmp_path: Path) -> None:
    sleeper = f'{_PYTHON} -c "import time; time.sleep(30)" {{target}}'
    root = make_host(
        tmp_path / "host",
        settings_text(test_command=sleeper, swaps=[("test_timeout_s: 600", "test_timeout_s: 1")]),
    )
    (root / "tests").mkdir()
    (root / "tests" / "test_good.py").write_text("", encoding="utf-8")
    ledger = _ledger(root)
    _, coder = _coder(ledger)
    result = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    assert (result["state"], result["reason"], result["exit_code"]) == ("done", "timed out", -1)


# -- full runs ----------------------------------------------------------------------------


def test_a_full_run_refuses_an_empty_target(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="full_target is not set"):
        ledger.tests_run("oracle", ctx["oracle_id"], "full")


def test_a_full_run_takes_full_target_and_its_scope_command(tmp_path: Path) -> None:
    full = f"{_PYTHON} -c \"print('9 passed')\" --full {{target}}"
    root = _host(tmp_path, full_target="tests", swaps=[("  full:\n", f"  full: {full}\n")])
    ledger = _ledger(root)
    ctx = bootstrap_module(ledger)
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["command"].endswith("--full tests")
    assert (result["passed"], result["ok"]) == (9, True)


def test_a_full_run_whose_tree_changed_is_stale_and_does_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx, _ = _coder(ledger)
    as_session(ledger, ctx["oracle_id"], "oracle")
    running = ledger.tests_run("oracle", ctx["oracle_id"], "full")

    (ledger.repo_root / "pkg" / "good.py").write_text("X = 2\n", encoding="utf-8")
    testrun.run(ledger.repo_root, ledger.db_path, running["test_run_id"])

    row = _row(ledger, running["test_run_id"])
    assert row["state"] == "stale"
    assert "working tree changed" in row["reason"]
    owed = ledger.take_self_wakeups(ctx["oracle_id"])
    assert "not counted" in owed[0]["pointer"]
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_phase_review_names_the_scope_and_a_run_still_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE phases SET state = 'handed_up', handed_up_at = '2000-01-01T00:00:00.000Z' "
            "WHERE phase_id = ?",
            (ctx["phase_id"],),
        )
    phase = ledger.conn.execute(
        "SELECT * FROM phases WHERE phase_id = ?", (ctx["phase_id"],)
    ).fetchone()
    message = ledger._full_run_needed(ledger.conn, phase)
    assert "scope 'full'" in message and "tests" in message
    assert "Call tests_run(scope='full')" in message

    running = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    message = ledger._full_run_needed(ledger.conn, phase)
    assert f"Test run {running['test_run_id']} is still running" in message


# -- the build in a full run ---------------------------------------------------------------


def _py(code: str) -> str:
    return f'{_PYTHON} -c "{code}"'


def _full_with_build(tmp_path: Path, build: str, swaps: list[tuple[str, str]] | None = None):
    ledger = _ledger(_host(tmp_path, full_target="tests", swaps=swaps))
    ctx = bootstrap_module(ledger)
    ledger.profile_set("oracle", ctx["oracle_id"], build_command=build)
    return ledger, ctx


def test_a_full_run_runs_the_build_after_the_tests_and_records_it(tmp_path: Path) -> None:
    ledger, ctx = _full_with_build(tmp_path, _py("print('built')"))
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is True
    assert result["build"]["state"] == "passed"
    assert result["build"]["exit_code"] == 0
    row = _row(ledger, result["test_run_id"])
    assert (row["build_command"], row["build_exit_code"]) == (_py("print('built')"), 0)
    assert "built" in row["build_output"]
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_a_failing_build_fails_the_full_run_and_carries_its_output(tmp_path: Path) -> None:
    build = _py("import sys; print('Module not found: next/headers'); sys.exit(3)")
    ledger, ctx = _full_with_build(tmp_path, build)
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is False
    assert "build" in result["reason"]
    assert result["build"]["state"] == "failed"
    assert result["build"]["exit_code"] == 3
    assert "Module not found: next/headers" in result["build"]["output"]
    assert (result["passed"], result["failed"]) == (3, 0)
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)
    row = ledger.conn.execute(
        "SELECT * FROM test_runs WHERE test_run_id = ?", (result["test_run_id"],)
    ).fetchone()
    assert "build failed" in testrun.wake_pointer(row)


def test_the_build_does_not_run_when_the_tests_fail(tmp_path: Path) -> None:
    failing = _py("import sys; sys.exit(1)")
    ledger, ctx = _full_with_build(
        tmp_path,
        _py("print('built')"),
        swaps=[("  full:\n", f"  full: {failing} {{target}}\n")],
    )
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is False
    assert _row(ledger, result["test_run_id"])["build_exit_code"] is None
    assert result["build"]["state"] == "not run"


def test_a_full_run_with_no_build_command_records_no_build(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is True
    assert "build" not in result
    row = _row(ledger, result["test_run_id"])
    assert (row["build_command"], row["build_exit_code"]) == (None, None)


def test_a_reused_full_run_does_not_build_twice(tmp_path: Path) -> None:
    counter = (tmp_path / "builds.txt").as_posix()
    ledger, ctx = _full_with_build(tmp_path, _py(f"open('{counter}', 'a').write('x')"))
    first = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    again = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert first["ok"] and again["ok"]
    assert again["reused"] is True
    assert again["build"]["state"] == "passed"
    assert (tmp_path / "builds.txt").read_text(encoding="utf-8") == "x"
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_a_full_run_made_before_the_build_command_was_set_does_not_count(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    first = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)
    ledger.profile_set("oracle", ctx["oracle_id"], build_command=_py("print('built')"))
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)
    second = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert second["test_run_id"] != first["test_run_id"]
    assert second["reused"] is False
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_the_build_runs_in_the_detached_runner_not_the_request_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = _hold_runs(monkeypatch)
    ledger, ctx = _full_with_build(tmp_path, _py("print('built')"))
    running = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert running["state"] == "running"
    assert started == [running["test_run_id"]]
    assert _row(ledger, running["test_run_id"])["build_exit_code"] is None

    testrun.run(ledger.repo_root, ledger.db_path, running["test_run_id"])
    done = ledger.test_run_get("oracle", ctx["oracle_id"], running["test_run_id"])
    assert (done["state"], done["ok"], done["build_exit_code"]) == ("done", True, 0)


def test_a_full_run_with_a_build_may_outlive_one_timeout_before_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger, ctx = _full_with_build(tmp_path, _py("print('built')"))
    running = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    past = utcnow() - timedelta(seconds=600 + testrun.OVERRUN_GRACE_S + 60)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET created_at = ? WHERE test_run_id = ?",
            (stamp(past), running["test_run_id"]),
        )
    assert testrun.sweep(ledger.conn) == []
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET build_command = NULL WHERE test_run_id = ?",
            (running["test_run_id"],),
        )
    assert testrun.sweep(ledger.conn) == [running["test_run_id"]]


# -- abandoned runs ---------------------------------------------------------------------


def test_sweep_abandons_a_run_whose_runner_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    alive = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    gone = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py", force=True)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET runner_pid = 999999999 WHERE test_run_id = ?",
            (gone["test_run_id"],),
        )

    assert testrun.sweep(ledger.conn) == [gone["test_run_id"]]
    assert _row(ledger, alive["test_run_id"])["state"] == "running"
    abandoned = _row(ledger, gone["test_run_id"])
    assert (abandoned["state"], abandoned["reason"]) == ("abandoned", testrun.NO_RUNNER)
    owed = ledger.take_self_wakeups(coder["agent_id"])
    assert "abandoned" in owed[0]["pointer"]


def test_sweep_abandons_a_run_long_past_its_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    run = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET created_at = '2000-01-01T00:00:00.000Z' WHERE test_run_id = ?",
            (run["test_run_id"],),
        )
    assert testrun.sweep(ledger.conn) == [run["test_run_id"]]


def test_the_detached_runner_records_the_run_by_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(testrun, "launcher", testrun.spawn)
    monkeypatch.setattr(review, "INLINE_WAIT_S", 0.0)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    run = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    # A fast runner can record the run before tests_run reads the row back.
    assert run["state"] in ("running", "done")
    if run["state"] == "running":
        assert _row(ledger, run["test_run_id"])["runner_pid"] is not None

    deadline = time.monotonic() + 60
    while _row(ledger, run["test_run_id"])["state"] == "running":
        assert time.monotonic() < deadline, "the runner did not record the run"
        time.sleep(0.2)
    row = _row(ledger, run["test_run_id"])
    assert (row["state"], row["passed"]) == ("done", 3)
    assert not testrun.log_path(ledger.db_path, run["test_run_id"]).exists()


# -- delivery -------------------------------------------------------------------------------


def test_the_stop_hook_delivers_a_recorded_test_result_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    run = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    testrun.run(ledger.repo_root, ledger.db_path, run["test_run_id"])

    blocked = events.handle_stop(ledger, {"session_id": coder["agent_id"]})
    assert blocked is not None and blocked["decision"] == "block"
    assert f"Test run {run['test_run_id']}" in blocked["reason"]
    assert events.handle_self_owed(ledger, {"session_id": coder["agent_id"]}) == {
        "text": None,
        "running": 0,
        "poll": True,
    }


def test_self_owed_answers_the_text_and_the_runs_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    as_session(ledger, ctx["oracle_id"], "oracle")
    first = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    ledger.tests_run("oracle", ctx["oracle_id"], "full", force=True)
    testrun.run(ledger.repo_root, ledger.db_path, first["test_run_id"])

    answer = events.handle_self_owed(ledger, {"session_id": ctx["oracle_id"]})
    assert answer is not None and answer["running"] == 1
    assert untimed(answer["text"]).startswith(f"Test run {first['test_run_id']} (full tests)")


def test_the_watchdog_reports_no_self_owed_wake_up_as_unsent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    run = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    testrun.run(ledger.repo_root, ledger.db_path, run["test_run_id"])
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE wakeups SET created_at = '2000-01-01T00:00:00.000Z'")
    listing = [{"sessionId": coder["agent_id"], "pid": 1, "status": "idle", "name": _CODER}]
    findings = scan(ledger.conn, listing, utcnow(), ledger.settings.watchdog)
    assert [f for f in findings if f.kind == "wake_unsent"] == []


# -- setup --------------------------------------------------------------------------------


def _fake_executor(
    output: str, exit_code: int = 0, duration_ms: int = 1000, timed_out: bool = False
) -> tuple[list[str], setup.Executor]:
    ran: list[str] = []

    def execute(command: str, cwd: Path, timeout_s: int) -> testing.Executed:
        ran.append(command)
        return testing.Executed(exit_code, output, duration_ms, timed_out)

    return ran, execute


def test_setup_reports_a_missing_test_command(tmp_path: Path) -> None:
    root = make_host(tmp_path / "host")
    report = setup.SetupReport()
    setup.check_tests(root, report)
    assert report.lines == ["test_command is not set: fill it in before a run"]


def test_setup_warns_when_full_target_is_empty(tmp_path: Path) -> None:
    root = make_host(tmp_path / "host", settings_text(test_command="pytest -q {target}"))
    report = setup.SetupReport()
    ran, execute = _fake_executor("")
    setup.check_tests(root, report, execute=execute)
    assert ran == []
    assert "full_target is not set" in report.text()


def test_setup_dry_runs_the_full_pytest_command(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(test_command="python -m pytest -q {target}", full_target="tests"),
    )
    report = setup.SetupReport()
    ran, execute = _fake_executor("4751 tests collected in 3.2s\n")
    setup.check_tests(root, report, execute=execute)
    assert ran == ["python -m pytest -q tests --collect-only -q"]
    assert "collects 4751 tests" in report.text()
    assert "allowed_skips is empty" in report.text()
    assert "--time-full-run" in report.text()


def test_setup_reports_a_collection_error_with_its_output(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(test_command="python -m pytest -q {target}", full_target="."),
    )
    report = setup.SetupReport()
    _, execute = _fake_executor("ERROR plans/jev/scripts/test_d.py - SystemExit\n1 error\n", 2)
    setup.check_tests(root, report, execute=execute)
    assert "failed with exit code 2" in report.text()
    assert "plans/jev/scripts/test_d.py" in report.text()


def test_setup_runs_the_command_through_the_shell_runner(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(test_command="plugins/run-tests {target}", full_target="tests"),
    )
    report = setup.SetupReport()
    ran, execute = _fake_executor("'plugins' is not recognized\n", 1)
    setup.check_tests(root, report, time_full_run=True, execute=execute)
    assert ran == ["plugins/run-tests tests"]
    assert "no collection dry run" in report.text()
    assert "does not count as clean: exit code 1" in report.text()


def test_setup_warns_when_a_full_run_takes_over_half_the_cap(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(test_command="python -m pytest -q {target}", full_target="tests"),
    )
    report = setup.SetupReport()
    _, execute = _fake_executor("10 passed, 2 skipped in 400s\n", duration_ms=400_000)
    setup.check_tests(root, report, time_full_run=True, execute=execute)
    text = report.text()
    assert "one full run took 400 s of the 600 s test_timeout_s" in text
    assert "more than half of test_timeout_s" in text and "pytest -n auto" in text
    assert "2 skipped test(s) that allowed_skips does not name" in text


def test_setup_warns_that_pytest_needs_rs_for_allowed_skips(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(
            test_command="python -m pytest -q {target}",
            full_target="tests",
            swaps=[("allowed_skips: []", "allowed_skips: [CORPUS]")],
        ),
    )
    report = setup.SetupReport()
    _, execute = _fake_executor("3 tests collected\n")
    setup.check_tests(root, report, execute=execute)
    assert "-rs or -ra" in report.text()


def test_a_coder_waiting_on_its_test_run_stops_without_the_handoff_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path))
    _, coder = _coder(ledger)
    ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    assert events.handle_stop(ledger, {"session_id": coder["agent_id"]}) is None


def test_an_oracle_waiting_on_its_full_run_is_not_told_to_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE agents SET state = 'idle' WHERE role IN ('manager', 'lead')")
    run = dict(ledger.conn.execute("SELECT * FROM runs").fetchone())
    oracle = {"agent_id": ctx["oracle_id"], "name": "oracle"}
    assert events._oracle_work_block(ledger, run, oracle) is not None
    ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert events._oracle_work_block(ledger, run, oracle) is None


# -- one test command per path prefix -----------------------------------------------------

_BY_PATH = {"apps/web": "W", "apps/web/e2e": "E", "packages/api": "A"}


def _plan(scope: str, target: str | None, claimed: list[str], by_path=None):
    return testing.plan_parts(_BY_PATH if by_path is None else by_path, scope, target, claimed)


def test_test_command_by_path_loads_with_normalized_prefixes(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(
            test_command="pytest -q {target}",
            swaps=[
                (
                    "test_command_by_path:\n",
                    "test_command_by_path:\n"
                    "  apps/web: npx vitest run {target}\n"
                    "  ./packages/api/: npm test {target}\n"
                    "  ..: nope {target}\n"
                    "  /abs: nope {target}\n"
                    "  empty:\n",
                )
            ],
        ),
    )
    settings = load_settings(root)
    assert settings.test_command_by_path == {
        "apps/web": "npx vitest run {target}",
        "packages/api": "npm test {target}",
    }


def test_a_settings_snapshot_keeps_test_command_by_path() -> None:
    from swarm_ledger.settings import Settings

    settings = Settings(test_command_by_path={"apps/web": "vitest {target}"})
    assert Settings.from_snapshot(settings.snapshot()).test_command_by_path == {
        "apps/web": "vitest {target}"
    }
    adopted = Settings()
    adopted.adopt_profile(settings.snapshot())
    assert adopted.test_command_by_path == {"apps/web": "vitest {target}"}


@pytest.mark.parametrize(
    ("scope", "target", "claimed", "expected"),
    [
        ("file", "apps/web/src/a.ts", [], [("apps/web", "apps/web/src/a.ts")]),
        ("file", "apps/web/e2e/a.ts", [], [("apps/web/e2e", "apps/web/e2e/a.ts")]),
        ("file", "apps/webby/a.ts", [], [(None, "apps/webby/a.ts")]),
        ("file", "lib/a.py", [], [(None, "lib/a.py")]),
        ("module", None, ["apps/web/a.ts", "apps/web/b.ts"], [("apps/web", "apps/web")]),
        (
            "module",
            None,
            ["packages/api/x.ts", "apps/web/a.ts"],
            [("apps/web", "apps/web"), ("packages/api", "packages/api")],
        ),
        ("module", None, ["apps/web/a.ts", "lib/a.py"], [(None, None), ("apps/web", "apps/web")]),
        ("module", None, ["lib/a.py"], [(None, None)]),
        ("module", None, [], [(None, None)]),
        (
            "module",
            "apps/web/src",
            ["apps/web/a.ts", "packages/api/x.ts"],
            [("apps/web", "apps/web/src")],
        ),
        ("phase", "lib", ["lib/a.py", "apps/web/a.ts"], [(None, "lib"), ("apps/web", "apps/web")]),
        (
            "full",
            "tests",
            ["lib/a.py"],
            [
                (None, "tests"),
                ("apps/web", "apps/web"),
                ("apps/web/e2e", "apps/web/e2e"),
                ("packages/api", "packages/api"),
            ],
        ),
        (
            "full",
            None,
            [],
            [
                ("apps/web", "apps/web"),
                ("apps/web/e2e", "apps/web/e2e"),
                ("packages/api", "packages/api"),
            ],
        ),
        ("full", "packages/api", ["lib/a.py"], [("packages/api", "packages/api")]),
    ],
)
def test_the_parts_a_scope_runs_follow_the_path_map(scope, target, claimed, expected) -> None:
    assert _plan(scope, target, claimed) == expected


@pytest.mark.parametrize("scope", ["file", "module", "phase", "full"])
def test_with_no_path_map_every_scope_runs_the_one_default_command(scope: str) -> None:
    assert _plan(scope, "tests", ["apps/web/a.ts"], by_path={}) == [(None, "tests")]


def _by_path_host(tmp_path: Path, mapping: dict[str, str], full_target: str = "tests") -> Path:
    block = "".join(f"  {prefix}: {command}\n" for prefix, command in mapping.items())
    return _host(
        tmp_path,
        full_target=full_target,
        swaps=[("test_command_by_path:\n", f"test_command_by_path:\n{block}")],
    )


def _says(text: str, summary: str) -> str:
    return f"{_PYTHON} -c \"print('{summary}')\" {text} {{target}}"


def test_a_file_run_uses_the_command_of_the_longest_matching_prefix(tmp_path: Path) -> None:
    root = _by_path_host(tmp_path, {"pkg": _says("--pkg", "7 passed")})
    ledger = _ledger(root)
    _, coder = _coder(ledger)
    mapped = ledger.tests_run(_CODER, coder["agent_id"], "file", "pkg/good.py")
    assert mapped["command"].endswith("--pkg pkg/good.py")
    assert (mapped["passed"], mapped["ok"]) == (7, True)
    default = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    assert (default["passed"], default["ok"]) == (3, True)


def test_a_module_run_with_no_target_refuses_the_unnamed_default_suite(
    tmp_path: Path,
) -> None:
    root = _by_path_host(
        tmp_path, {"pkg": _says("--pkg", "7 passed"), "web": _says("--web", "4 passed")}
    )
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    with pytest.raises(LedgerError, match="only your module's own tests"):
        ledger.tests_run("lead-p1-module-1", ctx["lead"]["agent_id"], "module")


def test_a_full_run_sums_every_part_and_keeps_one_row_and_a_header_per_part(
    tmp_path: Path,
) -> None:
    root = _by_path_host(
        tmp_path, {"pkg": _says("--pkg", "7 passed"), "web": _says("--web", "4 passed")}
    )
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    before = ledger.conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0]
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert ledger.conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0] == before + 1
    assert (result["passed"], result["failed"], result["exit_code"], result["ok"]) == (
        14,
        0,
        0,
        True,
    )
    row = _row(ledger, result["test_run_id"])
    parts = json.loads(row["command_parts_json"])
    assert [part["prefix"] for part in parts] == [None, "pkg", "web"]
    assert row["command"] == " ; ".join(part["command"] for part in parts)
    for header in ("== default ==", "== pkg ==", "== web =="):
        assert header in row["output"]
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_a_full_run_fails_when_one_part_fails_and_still_sums_the_others(tmp_path: Path) -> None:
    failing = _py("import sys; print('1 failed, 2 passed'); sys.exit(1)") + " {target}"
    root = _by_path_host(tmp_path, {"pkg": _says("--pkg", "7 passed"), "web": failing})
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is False
    assert (result["passed"], result["failed"], result["exit_code"]) == (12, 1, 1)
    assert "web" in result["reason"]
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_the_timeout_bounds_each_part_and_a_timed_out_part_fails_the_run(
    tmp_path: Path,
) -> None:
    slow = _py("import time; time.sleep(30)") + " {target}"
    root = _by_path_host(tmp_path, {"pkg": slow, "web": _says("--web", "4 passed")})
    settings = root / ".claude" / "sentinel-swarm.local.md"
    settings.write_text(
        settings.read_text(encoding="utf-8").replace("test_timeout_s: 600", "test_timeout_s: 1"),
        encoding="utf-8",
    )
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert (result["ok"], result["exit_code"]) == (False, -1)
    assert "timed out" in result["reason"]
    assert result["passed"] >= 4


def test_a_composite_run_may_outlive_one_timeout_before_the_sweep(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx, _ = _coder(ledger)
    parts = [{"prefix": None, "command": "a"}, {"prefix": "pkg", "command": "b"}]
    with write_tx(ledger.conn) as conn:
        cur = conn.execute(
            "INSERT INTO test_runs (run_id, agent_id, scope, command, state, timeout_s, "
            "command_parts_json, runner_pid, created_at) "
            "VALUES (?, ?, 'full', 'a ; b', 'running', 100, ?, ?, ?)",
            (
                ctx["run_id"],
                ctx["oracle_id"],
                json.dumps(parts),
                os.getpid(),
                stamp(utcnow() - timedelta(seconds=150)),
            ),
        )
        test_run_id = int(cur.lastrowid or 0)
    row = ledger.conn.execute(
        "SELECT * FROM test_runs WHERE test_run_id = ?", (test_run_id,)
    ).fetchone()
    later = utcnow() + timedelta(seconds=100)
    assert testrun._runner_gone(row, later) is False
    assert testrun._runner_gone(row, utcnow() + timedelta(seconds=400)) is True
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET command_parts_json = NULL WHERE test_run_id = ?", (test_run_id,)
        )
    single = ledger.conn.execute(
        "SELECT * FROM test_runs WHERE test_run_id = ?", (test_run_id,)
    ).fetchone()
    assert testrun._runner_gone(single, later) is True


def test_a_second_identical_composite_call_reuses_the_first_run(tmp_path: Path) -> None:
    root = _by_path_host(
        tmp_path, {"pkg": _says("--pkg", "7 passed"), "web": _says("--web", "4 passed")}
    )
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    first = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    second = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert first["reused"] is False
    assert (second["reused"], second["reused_from"]) == (True, first["test_run_id"])
    assert second["command"] == first["command"]


def test_a_mapped_prefix_runs_without_a_default_command(tmp_path: Path) -> None:
    text = settings_text(
        swaps=[("test_command_by_path:\n", f"test_command_by_path:\n  pkg: {_PASS}\n")]
    )
    root = make_host(tmp_path / "host", text)
    (root / "pkg").mkdir()
    (root / "pkg" / "good.py").write_text("X = 1\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_good.py").write_text("", encoding="utf-8")
    _git_repo(root)
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    result = ledger.tests_run("lead-p1-module-1", ctx["lead"]["agent_id"], "module", "pkg")
    assert result["ok"] is True


def test_profile_set_takes_test_command_by_path_and_tests_run_reads_it(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx, _ = _coder(ledger)
    mapping = {"pkg": _says("--pkg", "6 passed")}
    set_result = ledger.profile_set("oracle", ctx["oracle_id"], test_command_by_path=mapping)
    assert set_result["test_command_by_path"] == mapping
    other = _ledger(tmp_path / "host")
    result = other.tests_run("lead-p1-module-1", ctx["lead"]["agent_id"], "module", "pkg/good.py")
    assert (result["passed"], result["ok"]) == (6, True)
    ledger.profile_set("oracle", ctx["oracle_id"], test_command_by_path={})
    assert ledger.profile_set("oracle", ctx["oracle_id"])["test_command_by_path"] == {}


def test_profile_set_refuses_a_path_entry_it_cannot_use(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="test_command_by_path"):
        ledger.profile_set("oracle", ctx["oracle_id"], test_command_by_path={"../x": "t {target}"})
    with pytest.raises(LedgerError, match="test_command_by_path"):
        ledger.profile_set("oracle", ctx["oracle_id"], test_command_by_path={"pkg": " "})


def test_a_part_that_ran_no_tests_fails_the_run_even_when_it_exits_zero(tmp_path: Path) -> None:
    quiet = _py("print('no tests ran')") + " {target}"
    root = _by_path_host(tmp_path, {"pkg": _says("--pkg", "7 passed"), "web": quiet})
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is False
    assert "web: no tests ran" in result["reason"]
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


# -- lint and build commands per path prefix ----------------------------------------------


def test_lint_and_build_command_by_path_load_with_normalized_prefixes(tmp_path: Path) -> None:
    root = make_host(
        tmp_path / "host",
        settings_text(
            test_command="pytest -q {target}",
            swaps=[
                (
                    "lint_command_by_path:\n",
                    "lint_command_by_path:\n  ./apps/web/: npm --prefix apps/web run lint\n"
                    "  ..: nope\n",
                ),
                (
                    "build_command_by_path:\n",
                    "build_command_by_path:\n  packages/api: npm --prefix packages/api run build\n"
                    "  empty:\n",
                ),
            ],
        ),
    )
    settings = load_settings(root)
    assert settings.lint_command_by_path == {"apps/web": "npm --prefix apps/web run lint"}
    assert settings.build_command_by_path == {"packages/api": "npm --prefix packages/api run build"}


def test_a_settings_snapshot_keeps_lint_and_build_command_by_path() -> None:
    from swarm_ledger.settings import Settings

    settings = Settings(
        lint_command_by_path={"apps/web": "lint-web"}, build_command_by_path={"apps/web": "b"}
    )
    adopted = Settings()
    adopted.adopt_profile(settings.snapshot())
    assert adopted.lint_command_by_path == {"apps/web": "lint-web"}
    assert adopted.build_command_by_path == {"apps/web": "b"}
    assert Settings.from_snapshot(settings.snapshot()).build_command_by_path == {"apps/web": "b"}


def test_a_full_build_takes_the_default_command_first_then_each_prefix_in_order() -> None:
    from swarm_ledger.settings import Settings

    settings = Settings(build_command_by_path={"web": "bw", "api": "ba"})
    assert settings.full_build_parts() == [("api", "ba"), ("web", "bw")]
    settings.build_command = "root"
    assert settings.full_build_parts() == [(None, "root"), ("api", "ba"), ("web", "bw")]
    assert settings.full_build_text() == "root ; ba ; bw"
    assert Settings().full_build_text() is None


def _build_by_path(
    ledger: Ledger, ctx: dict, mapping: dict[str, str], build_command: str | None = None
) -> None:
    ledger.profile_set(
        "oracle", ctx["oracle_id"], build_command=build_command, build_command_by_path=mapping
    )


def test_a_full_run_builds_every_prefix_and_keeps_one_row_with_a_header_per_part(
    tmp_path: Path,
) -> None:
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    _build_by_path(
        ledger,
        ctx,
        {"web": _py("print('web built')"), "api": _py("print('api built')")},
        build_command=_py("print('root built')"),
    )
    before = ledger.conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0]
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert ledger.conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0] == before + 1
    assert result["ok"] is True
    assert (result["build"]["state"], result["build"]["exit_code"]) == ("passed", 0)
    row = _row(ledger, result["test_run_id"])
    parts = json.loads(row["build_parts_json"])
    assert [part["prefix"] for part in parts] == [None, "api", "web"]
    assert row["build_command"] == " ; ".join(part["command"] for part in parts)
    for header in ("== default ==", "== api ==", "== web =="):
        assert header in row["build_output"]
    for built in ("root built", "api built", "web built"):
        assert built in row["build_output"]
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_a_full_run_with_one_build_part_stores_no_parts_list(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    _build_by_path(ledger, ctx, {"web": _py("print('web built')")})
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is True
    row = _row(ledger, result["test_run_id"])
    assert row["build_parts_json"] is None
    assert row["build_command"] == _py("print('web built')")
    assert "== " not in row["build_output"]


def test_a_failing_build_part_fails_the_run_and_the_others_still_run(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    _build_by_path(
        ledger,
        ctx,
        {
            "api": _py("import sys; print('api broke'); sys.exit(4)"),
            "web": _py("print('web built')"),
        },
    )
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert result["ok"] is False
    assert result["reason"].startswith("api: build failed")
    assert (result["build"]["state"], result["build"]["exit_code"]) == ("failed", 4)
    assert "api broke" in result["build"]["output"]
    assert "web built" in result["build"]["output"]
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_a_timed_out_build_part_fails_the_run(tmp_path: Path) -> None:
    root = _host(tmp_path, full_target="tests")
    settings = root / ".claude" / "sentinel-swarm.local.md"
    settings.write_text(
        settings.read_text(encoding="utf-8").replace("test_timeout_s: 600", "test_timeout_s: 1"),
        encoding="utf-8",
    )
    ledger = _ledger(root)
    ctx = bootstrap_module(ledger)
    _build_by_path(
        ledger,
        ctx,
        {"slow": _py("import time; time.sleep(30)"), "web": _py("print('web built')")},
    )
    result = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert (result["ok"], result["build"]["state"], result["build"]["exit_code"]) == (
        False,
        "timed out",
        -1,
    )
    assert "slow: build timed out" in result["reason"]


def test_a_reused_full_run_does_not_rebuild_the_prefixes(tmp_path: Path) -> None:
    counter = (tmp_path / "builds.txt").as_posix()
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    _build_by_path(
        ledger,
        ctx,
        {
            "a": _py(f"open('{counter}', 'a').write('a')"),
            "b": _py(f"open('{counter}', 'a').write('b')"),
        },
    )
    first = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    again = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert first["ok"] and again["ok"]
    assert again["reused"] is True
    assert again["build"]["state"] == "passed"
    assert (tmp_path / "builds.txt").read_text(encoding="utf-8") == "ab"
    assert (
        _row(ledger, again["test_run_id"])["build_parts_json"]
        == (_row(ledger, first["test_run_id"])["build_parts_json"])
    )


def test_a_full_run_made_before_a_build_prefix_was_added_does_not_count(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    ledger.profile_set("oracle", ctx["oracle_id"], build_command=_py("print('built')"))
    first = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)
    _build_by_path(ledger, ctx, {"web": _py("print('web built')")})
    assert not ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)
    phase = ledger.conn.execute("SELECT * FROM phases").fetchone()
    message = ledger._full_run_needed(ledger.conn, phase)
    assert repr(ledger.settings.full_build_text()) in message
    assert "ran with a different build_command" in message
    second = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    assert second["test_run_id"] != first["test_run_id"]
    assert second["reused"] is False
    assert ledger._passing_full_test_after(ledger.conn, ctx["run_id"], None)


def test_the_sweep_allows_limit_for_each_build_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold_runs(monkeypatch)
    ledger = _ledger(_host(tmp_path, full_target="tests"))
    ctx = bootstrap_module(ledger)
    _build_by_path(ledger, ctx, {"a": _py("print(1)"), "b": _py("print(2)"), "c": _py("print(3)")})
    running = ledger.tests_run("oracle", ctx["oracle_id"], "full")
    limit = 4 * 600 + testrun.OVERRUN_GRACE_S
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET created_at = ? WHERE test_run_id = ?",
            (stamp(utcnow() - timedelta(seconds=limit - 60)), running["test_run_id"]),
        )
    assert testrun.sweep(ledger.conn) == []
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET created_at = ? WHERE test_run_id = ?",
            (stamp(utcnow() - timedelta(seconds=limit + 60)), running["test_run_id"]),
        )
    assert testrun.sweep(ledger.conn) == [running["test_run_id"]]


def test_profile_set_takes_lint_and_build_command_by_path_and_clears_them(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx = bootstrap_module(ledger)
    lint = {"apps/web": "npm --prefix apps/web run lint"}
    build = {"apps/web": "npm --prefix apps/web run build"}
    result = ledger.profile_set(
        "oracle", ctx["oracle_id"], lint_command_by_path=lint, build_command_by_path=build
    )
    assert (result["lint_command_by_path"], result["build_command_by_path"]) == (lint, build)
    other = _ledger(tmp_path / "host")
    other.adopt_run_profile(ctx["run_id"])
    assert other.settings.lint_command_by_path == lint
    assert other.settings.build_command_by_path == build
    cleared = ledger.profile_set(
        "oracle", ctx["oracle_id"], lint_command_by_path={}, build_command_by_path={}
    )
    assert (cleared["lint_command_by_path"], cleared["build_command_by_path"]) == ({}, {})


def test_profile_set_refuses_a_lint_or_build_path_entry_it_cannot_use(tmp_path: Path) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="lint_command_by_path"):
        ledger.profile_set("oracle", ctx["oracle_id"], lint_command_by_path={"../x": "lint"})
    with pytest.raises(LedgerError, match="build_command_by_path"):
        ledger.profile_set("oracle", ctx["oracle_id"], build_command_by_path={"pkg": " "})
    with pytest.raises(LedgerError, match="starts a server or a watcher"):
        ledger.profile_set("oracle", ctx["oracle_id"], build_command_by_path={"web": "npm run dev"})


@pytest.mark.parametrize(
    ("scope", "caller", "role", "target"),
    [
        ("module", "lead-p1-module-1", "lead", None),
        ("module", "lead-p1-module-1", "lead", "."),
        ("module", "lead-p1-module-1", "lead", "tests"),
        ("module", "lead-p1-module-1", "lead", "tests/test_other.py"),
        ("module", "lead-p1-module-1", "lead", "./..."),
        ("phase", "mgr-p1-phase-1", "manager", None),
        ("phase", "mgr-p1-phase-1", "manager", "tests"),
    ],
)
def test_a_module_or_phase_run_refuses_tests_outside_its_scope(
    tmp_path: Path, scope: Literal["module", "phase"], caller: str, role: str, target: str | None
) -> None:
    root = _host(tmp_path)
    (root / "tests" / "test_other.py").write_text("", encoding="utf-8")
    ledger = _ledger(root)
    ctx, _ = _coder(ledger)
    with pytest.raises(LedgerError, match="tests/test_good.py"):
        ledger.tests_run(caller, ctx[role]["agent_id"], scope, target)


@pytest.mark.parametrize(
    "target", ["tests/test_good.py", "tests/test_good.py::test_x", "tests", "tests/..."]
)
def test_a_module_run_takes_its_own_test_files(tmp_path: Path, target: str) -> None:
    ledger = _ledger(_host(tmp_path))
    ctx, _ = _coder(ledger)
    result = ledger.tests_run("lead-p1-module-1", ctx["lead"]["agent_id"], "module", target)
    assert result["ok"] is True


_FAIL = f'{_PYTHON} -c "import sys; sys.exit(1)" {{target}}'


def _capped(tmp_path: Path, cap: str) -> tuple[Ledger, dict]:
    root = _host(tmp_path)
    swaps = [("  test_cap: 10\n", f"  test_cap: {cap}\n")]
    (root / ".claude" / "sentinel-swarm.local.md").write_text(
        settings_text(test_command=_FAIL, swaps=swaps), encoding="utf-8"
    )
    ledger = _ledger(root)
    _, coder = _coder(ledger)
    return ledger, coder


def test_a_coder_at_the_test_cap_is_refused_another_run(tmp_path: Path) -> None:
    ledger, coder = _capped(tmp_path, "2")
    for _ in range(2):
        ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py", force=True)

    with pytest.raises(LedgerError, match="2 failed runs.*message_post.*end your turn"):
        ledger.tests_run(_CODER, coder["agent_id"], "file", "pkg/good.py", force=True)
    assert ledger.conn.execute("SELECT COUNT(*) FROM test_runs").fetchone()[0] == 2


def test_a_test_cap_of_zero_never_refuses(tmp_path: Path) -> None:
    ledger, coder = _capped(tmp_path, "0")
    for _ in range(3):
        ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py", force=True)


def test_the_test_cap_is_ten_unless_the_settings_name_one(tmp_path: Path) -> None:
    assert load_settings(_host(tmp_path)).escalation.test_cap == 10


@pytest.mark.parametrize(
    ("scope", "duration_ms", "warns"),
    [("file", 180_001, True), ("file", 180_000, False), ("full", 600_000, False)],
)
def test_a_file_run_over_three_minutes_says_so(scope: str, duration_ms: int, warns: bool) -> None:
    row = {
        "test_run_id": 7,
        "scope": scope,
        "target": "tests/test_a.py",
        "state": "done",
        "reason": None,
        "exit_code": 0,
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "allowed_skipped": 0,
        "build_exit_code": None,
        "duration_ms": duration_ms,
    }
    assert ("over 3 minutes" in testrun.wake_pointer(cast(sqlite3.Row, row))) is warns


def test_a_test_run_returns_its_output_only_when_a_failure_is_asked_for(tmp_path: Path) -> None:
    run_target = (
        f'{_PYTHON} -c "import runpy, sys; runpy.run_path(sys.argv[1]); '
        "print('3 passed')\" {target}"
    )
    ledger = _ledger(make_host(tmp_path / "plain", settings_text(test_command=run_target)))
    (ledger.repo_root / "pkg").mkdir()
    (ledger.repo_root / "tests").mkdir()
    (ledger.repo_root / "tests" / "test_good.py").write_text("X = 1\n", encoding="utf-8")
    _git_repo(ledger.repo_root)
    _, coder = _coder(ledger)
    good = next(ledger.repo_root.glob("tests/test_good.py"))

    passed = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    got = ledger.test_run_get(_CODER, coder["agent_id"], passed["test_run_id"], output=True)
    assert passed["ok"] and "output" not in passed and "output" not in got

    good.write_text("raise AssertionError('broke here')\n", encoding="utf-8")
    failed = ledger.tests_run(_CODER, coder["agent_id"], "file", "tests/test_good.py")
    plain = ledger.test_run_get(_CODER, coder["agent_id"], failed["test_run_id"])
    assert failed["ok"] is False and "output" not in failed and "output" not in plain
    assert (plain["state"], plain["ok"]) == ("done", False)

    asked = ledger.test_run_get(_CODER, coder["agent_id"], failed["test_run_id"], output=True)
    assert "broke here" in asked["output"]
