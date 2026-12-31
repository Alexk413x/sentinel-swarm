from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import bootstrap_module

from swarm_ledger import fleet, panel
from swarm_ledger.ledger import Ledger

pytestmark = pytest.mark.usefixtures("claude_sessions")


@pytest.fixture(autouse=True)
def _no_real_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(panel, "live_sessions", lambda sessions_dir=None: {})


def _entry(host: Path) -> dict:
    (entry,) = fleet.read([host])["repos"]
    return entry


def test_a_repo_without_a_ledger_reports_the_error_and_no_run(tmp_path: Path) -> None:
    entry = _entry(tmp_path)

    assert entry["name"] == tmp_path.name
    assert entry["error"] == "no ledger"
    assert entry["run"] is None


def test_the_summary_names_the_run_its_phases_and_its_sessions(ledger: Ledger, host: Path) -> None:
    ctx = bootstrap_module(ledger)

    entry = _entry(host)

    assert entry["run"]["run_id"] == ctx["run_id"]
    assert (entry["run"]["state"], entry["run"]["ended"]) == ("active", False)
    assert [phase["name"] for phase in entry["phases"]] == ["p1-phase-1"]
    assert entry["sessions"]["live"] >= 3
    assert entry["questions"] == [] and entry["permissions"] == [] and entry["paused"] is None


def test_the_summary_is_far_smaller_than_the_panel_document(ledger: Ledger, host: Path) -> None:
    bootstrap_module(ledger)

    short = len(json.dumps(fleet.read([host])))
    full = len(json.dumps(panel.document(host)))

    assert short * 3 < full


def test_a_directive_and_its_state_show_in_the_summary(ledger: Ledger, host: Path) -> None:
    bootstrap_module(ledger)
    sent = ledger.directive_submit("skill", "coordinator", "Use the v2 API of repo-a.")

    (directive,) = _entry(host)["directives"]

    assert directive["directive_id"] == sent["directive_id"]
    assert directive["status"] == "unread"


def test_the_token_holds_while_nothing_changes_and_moves_with_a_change(
    ledger: Ledger, host: Path
) -> None:
    bootstrap_module(ledger)
    first = _entry(host)["token"]
    assert _entry(host)["token"] == first

    ledger.directive_submit("skill", "coordinator", "Hold phase 2.")

    assert _entry(host)["token"] != first


def test_the_token_ignores_elapsed_time_and_session_counts() -> None:
    run = {"run_id": 1, "state": "active"}
    entry = {"name": "r", "run": {**run, "elapsed_s": 5}, "sessions": {"working": 4}}
    later = {"name": "r", "run": {**run, "elapsed_s": 65}, "sessions": {"working": 2}}
    paused = {"name": "r", "run": {**run, "state": "paused", "elapsed_s": 65}}

    assert fleet._token(entry) == fleet._token(later)
    assert fleet._token(entry) != fleet._token(paused)


def test_long_text_is_cut() -> None:
    cut = fleet._cut("word " * 200)

    assert cut is not None and len(cut) == fleet.TEXT_CHARS and cut.endswith("…")


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_wait_returns_at_once_for_a_repo_with_no_token(ledger: Ledger, host: Path) -> None:
    bootstrap_module(ledger)
    clock = _Clock()

    result = fleet.wait([host], {}, 600, sleep=clock.sleep, clock=clock.time)

    assert result["changed"] == [host.name]
    assert result["timed_out"] is False
    assert clock.sleeps == []


def test_wait_returns_at_once_when_the_token_is_already_stale(ledger: Ledger, host: Path) -> None:
    bootstrap_module(ledger)
    stale = _entry(host)["token"]
    ledger.directive_submit("skill", "coordinator", "Hold phase 2.")
    clock = _Clock()

    result = fleet.wait([host], {host.name: stale}, 600, sleep=clock.sleep, clock=clock.time)

    assert result["changed"] == [host.name]
    assert clock.sleeps == []


def test_wait_sleeps_until_a_repo_changes(ledger: Ledger, host: Path) -> None:
    bootstrap_module(ledger)
    token = _entry(host)["token"]
    clock = _Clock()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if len(clock.sleeps) == 2:
            ledger.directive_submit("skill", "coordinator", "Hold phase 2.")

    result = fleet.wait([host], {host.name: token}, 600, 15, sleep=sleep, clock=clock.time)

    assert result["changed"] == [host.name]
    assert result["timed_out"] is False
    assert clock.sleeps == [15, 15]


def test_wait_times_out_with_no_change(ledger: Ledger, host: Path) -> None:
    bootstrap_module(ledger)
    token = _entry(host)["token"]
    clock = _Clock()

    result = fleet.wait([host], {host.name: token}, 40, 15, sleep=clock.sleep, clock=clock.time)

    assert result["changed"] == []
    assert result["timed_out"] is True
    assert clock.sleeps == [15, 15, 10]


def test_main_prints_one_entry_per_repo(
    ledger: Ledger, host: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bootstrap_module(ledger)
    other = tmp_path / "no-ledger-repo"
    other.mkdir()

    assert fleet.main(["--repo", str(host), "--repo", str(other)]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert [entry["name"] for entry in printed["repos"]] == [host.name, other.name]


def test_main_refuses_two_repos_with_one_folder_name(tmp_path: Path) -> None:
    first, second = tmp_path / "a" / "api", tmp_path / "b" / "api"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    with pytest.raises(SystemExit):
        fleet.main(["--repo", str(first), "--repo", str(second)])


def test_main_refuses_a_malformed_since() -> None:
    with pytest.raises(SystemExit):
        fleet.main(["--repo", ".", "--wait", "1", "--since", "no-token"])
