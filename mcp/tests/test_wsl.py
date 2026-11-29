from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from swarm_ledger import db, lock, paths, wsl

MOUNTS = (
    "/dev/sdc / ext4 rw,relatime 0 0\n"
    "C:\\134 /mnt/c 9p rw,noatime,aname=drvfs;path=C:\\;uid=1000 0 0\n"
    "tools /mnt/c/with\\040space drvfs rw 0 0\n"
    "tmpfs /mnt/wsl tmpfs rw 0 0\n"
)


def _done(returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> Any:
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class Calls:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.argv: list[list[str]] = []
        self.result = result if result is not None else _done()
        self.error = error

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        assert kwargs["timeout"] > 0
        self.argv.append(argv)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.parametrize(
    "environ, exists, version, expected",
    [
        ({"WSL_DISTRO_NAME": "Ubuntu"}, False, "Linux", True),
        ({}, True, "Linux", True),
        ({}, False, "Linux version 6.1 (microsoft-standard-WSL2)", True),
        ({}, False, "Linux version 6.1 (Microsoft@Microsoft.com)", True),
        ({}, False, "Linux version 6.1 (gcc)", False),
    ],
)
def test_wsl_is_detected_from_the_environment_the_interop_file_or_the_kernel(
    environ: dict[str, str], exists: bool, version: str, expected: bool
) -> None:
    assert wsl.detect_wsl(environ, lambda path: exists, lambda: version) is expected


def test_a_missing_proc_version_is_not_wsl() -> None:
    def missing() -> str:
        raise OSError

    assert wsl.detect_wsl({}, lambda path: False, missing) is False


@pytest.mark.parametrize(
    "platform, in_wsl, expected",
    [
        ("win32", False, "windows"),
        ("linux", True, "wsl"),
        ("linux", False, "other"),
        ("darwin", True, "other"),
    ],
)
def test_the_host_kind_follows_the_platform(platform: str, in_wsl: bool, expected: str) -> None:
    assert wsl.host_kind(platform, in_wsl) == expected


def test_the_side_label_names_the_platform_or_the_distribution() -> None:
    assert wsl.side("win32", False, {}) == "windows"
    assert wsl.side("linux", True, {"WSL_DISTRO_NAME": "Ubuntu"}) == "wsl:Ubuntu"
    assert wsl.side("linux", True, {}) == "wsl"
    assert wsl.side("linux", False, {}) == "linux"
    assert wsl.side("darwin", False, {}) == "darwin"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("C:\\Users\\x\\repo", "/mnt/c/Users/x/repo"),
        ("C:/Users/x/repo", "/mnt/c/Users/x/repo"),
        ("d:\\a\\\\b\\", "/mnt/d/a/b"),
        ("C:\\", "/mnt/c"),
        ("C:", "/mnt/c"),
        ("/home/x/repo", "/home/x/repo"),
        ("relative/path", "relative/path"),
        ("C:relative", "C:relative"),
        ("", ""),
    ],
)
def test_a_windows_path_becomes_a_mount_path_under_wsl(raw: str, expected: str) -> None:
    assert wsl.to_local(raw, wsl.WSL) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("/mnt/c/Users/x/repo", "C:\\Users\\x\\repo"),
        ("/mnt/d", "D:\\"),
        ("/mnt/c/", "C:\\"),
        ("/mnt/wsl/x", "/mnt/wsl/x"),
        ("/home/x", "/home/x"),
        ("C:\\Users\\x", "C:\\Users\\x"),
    ],
)
def test_a_mount_path_becomes_a_windows_path_on_windows(raw: str, expected: str) -> None:
    assert wsl.to_local(raw, wsl.WINDOWS) == expected


@pytest.mark.parametrize("raw", ["C:\\Users\\x", "/mnt/c/Users/x", "/home/x"])
def test_other_platforms_leave_every_path_alone(raw: str) -> None:
    assert wsl.to_local(raw, wsl.OTHER) == raw


def test_the_windows_form_is_the_same_for_both_spellings() -> None:
    assert wsl.windows_form("/mnt/c/Users/x", wsl.WSL) == wsl.windows_form(
        "C:\\Users\\x", wsl.WINDOWS
    )
    assert wsl.windows_form("/mnt/c/Users/x", wsl.OTHER) == "/mnt/c/Users/x"


def test_only_mount_paths_under_wsl_compare_without_case() -> None:
    assert wsl.fold_case("/mnt/c/Users/X", wsl.WSL) == "/mnt/c/users/x"
    assert wsl.fold_case("/home/X", wsl.WSL) == "/home/X"
    assert wsl.fold_case("/mnt/c/Users/X", wsl.OTHER) == "/mnt/c/Users/X"


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/mnt/c/Users/x/ledger.db", "9p"),
        ("/mnt/c/with space/ledger.db", "drvfs"),
        ("/mnt/c", "9p"),
        ("/mnt/wsl/x", "tmpfs"),
        ("/mnt/cc/x", "ext4"),
        ("/home/x/ledger.db", "ext4"),
    ],
)
def test_the_filesystem_type_is_the_longest_matching_mount(path: str, expected: str) -> None:
    assert wsl.filesystem_type(path, MOUNTS) == expected


def test_only_shared_filesystems_under_wsl_need_the_delete_journal() -> None:
    on_drvfs = Path("/mnt/c/Users/x/.sentinel-swarm/ledger.db")
    assert wsl.on_shared_filesystem(on_drvfs, wsl.WSL, MOUNTS) is True
    assert wsl.on_shared_filesystem(Path("/home/x/ledger.db"), wsl.WSL, MOUNTS) is False
    assert wsl.on_shared_filesystem(on_drvfs, wsl.OTHER, MOUNTS) is False
    assert wsl.on_shared_filesystem(on_drvfs, wsl.WINDOWS, MOUNTS) is False


@pytest.mark.parametrize(
    "own, other, expected",
    [
        ("windows", "wsl:Ubuntu", True),
        ("wsl:Ubuntu", "windows", True),
        ("wsl:Ubuntu", "wsl:Debian", True),
        ("wsl:Ubuntu", "wsl:Ubuntu", False),
        ("windows", "windows", False),
        ("linux", "darwin", False),
        ("linux", "windows", False),
        ("windows", "linux", False),
    ],
)
def test_only_windows_and_wsl_sides_cross_the_boundary(
    own: str, other: str, expected: bool
) -> None:
    assert wsl.crosses_boundary(own, other) is expected


def test_tasklist_finds_a_live_windows_pid() -> None:
    run = Calls(_done(stdout=b'"python.exe","4242","Console","1","12,000 K"\r\n'))
    assert wsl.pid_alive_on("windows", 4242, run) is True
    assert run.argv == [["tasklist.exe", "/FI", "PID eq 4242", "/FO", "CSV", "/NH"]]


def test_tasklist_reports_a_missing_windows_pid_as_dead() -> None:
    run = Calls(_done(stdout=b"INFO: No tasks are running which match the specified criteria.\r\n"))
    assert wsl.pid_alive_on("windows", 4242, run) is False


def test_tasklist_does_not_match_a_pid_in_another_column() -> None:
    run = Calls(_done(stdout=b'"4242.exe","77","Console","1","1 K"\r\n'))
    assert wsl.pid_alive_on("windows", 4242, run) is False


@pytest.mark.parametrize(
    "result, error",
    [
        (_done(returncode=1, stdout=b"boom"), None),
        (_done(stdout=b""), None),
        (None, FileNotFoundError("tasklist.exe")),
        (None, subprocess.TimeoutExpired("tasklist.exe", 5)),
    ],
)
def test_a_tasklist_that_cannot_answer_raises_check_failed(
    result: Any, error: Exception | None
) -> None:
    with pytest.raises(wsl.CheckFailed):
        wsl.pid_alive_on("windows", 4242, Calls(result, error))


def test_wsl_kill_zero_names_the_distribution() -> None:
    run = Calls(_done())
    assert wsl.pid_alive_on("wsl:Ubuntu-22.04", 77, run) is True
    assert run.argv == [["wsl.exe", "-d", "Ubuntu-22.04", "-e", "kill", "-0", "77"]]


def test_wsl_kill_zero_without_a_distribution_uses_the_default() -> None:
    run = Calls(_done())
    wsl.pid_alive_on("wsl", 77, run)
    assert run.argv == [["wsl.exe", "-e", "kill", "-0", "77"]]


def test_wsl_kill_reports_a_missing_process_as_dead_and_a_foreign_one_as_live() -> None:
    gone = Calls(_done(1, stderr=b"kill: (77) - No such process\n"))
    assert wsl.pid_alive_on("wsl:Ubuntu", 77, gone) is False
    other_user = Calls(_done(1, stderr=b"kill: (77) - Operation not permitted\n"))
    assert wsl.pid_alive_on("wsl:Ubuntu", 77, other_user) is True


@pytest.mark.parametrize(
    "other, result, error",
    [
        ("wsl:Ubuntu", _done(1, stderr=b"W\x00S\x00L\x00 error"), None),
        ("wsl:Ubuntu", None, subprocess.TimeoutExpired("wsl.exe", 5)),
        ("wsl:Ubuntu", None, FileNotFoundError("wsl.exe")),
        ("wsl:--shutdown", _done(), None),
        ("wsl:a b", _done(), None),
    ],
)
def test_a_wsl_check_that_cannot_answer_raises_check_failed(
    other: str, result: Any, error: Exception | None
) -> None:
    run = Calls(result, error)
    with pytest.raises(wsl.CheckFailed):
        wsl.pid_alive_on(other, 77, run)
    if other.startswith("wsl:--") or " " in other:
        assert run.argv == []


def test_wslpath_converts_a_path_and_returns_none_when_it_fails() -> None:
    run = Calls(_done(stdout=b"\\\\wsl.localhost\\Ubuntu\\opt\\icon.png\n"))
    assert (
        wsl.to_windows_path(Path("/opt/icon.png"), run)
        == "\\\\wsl.localhost\\Ubuntu\\opt\\icon.png"
    )
    assert run.argv == [["wslpath", "-w", "/opt/icon.png"]]
    assert wsl.to_windows_path(Path("/x"), Calls(_done(1))) is None
    assert wsl.to_windows_path(Path("/x"), Calls(error=FileNotFoundError("wslpath"))) is None


@pytest.fixture
def as_wsl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wsl, "host_kind", lambda platform=None, wsl=None: "wsl")


def test_same_path_matches_a_windows_spelling_of_this_repo_under_wsl(
    as_wsl: None,
) -> None:
    root = Path("/mnt/c/Users/x/repo")
    assert paths.same_path("C:\\Users\\x\\repo", root)
    assert paths.same_path("C:/Users/x/repo", root)
    assert paths.same_path("c:\\USERS\\X\\Repo", root)
    assert not paths.same_path("C:\\Users\\x\\other", root)


def test_same_path_stays_case_sensitive_outside_the_mounts_under_wsl(as_wsl: None) -> None:
    assert not paths.same_path("/home/X/repo", Path("/home/x/repo"))


def test_same_path_does_not_translate_on_plain_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wsl, "host_kind", lambda platform=None, wsl=None: "other")
    assert not paths.same_path("C:\\Users\\x\\repo", Path("/mnt/c/Users/x/repo"))


def test_a_windows_git_file_resolves_to_the_main_checkout_under_wsl(
    as_wsl: None, tmp_path: Path
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: C:/Users/x/repo/.git/worktrees/wt\n", encoding="utf-8")
    assert db.main_git_dir(worktree) == Path("/mnt/c/Users/x/repo/.git")
    assert db.ledger_path(worktree) == Path("/mnt/c/Users/x/repo/.sentinel-swarm/ledger.db")
    assert not (worktree / "C:").exists()


def test_a_wsl_git_file_resolves_to_the_main_checkout_on_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(wsl, "host_kind", lambda platform=None, wsl=None: "windows")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /mnt/c/Users/x/repo/.git/worktrees/wt\n", "utf-8")
    seen: list[str] = []
    real = wsl.to_local

    def spy(raw: str, kind: str | None = None) -> str:
        seen.append(real(raw, kind))
        return seen[-1]

    monkeypatch.setattr(wsl, "to_local", spy)
    db.main_git_dir(worktree)
    assert seen == ["C:\\Users\\x\\repo\\.git\\worktrees\\wt"]


def test_a_relative_gitdir_is_still_joined_under_the_worktree(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: ../main/.git/worktrees/wt\n", encoding="utf-8")
    assert db.main_git_dir(worktree) == (tmp_path / "main" / ".git").resolve()


def test_the_journal_mode_is_delete_on_a_shared_mount_and_wal_elsewhere(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(wsl, "on_shared_filesystem", lambda path: str(path).startswith("/mnt/c"))
    assert db.journal_mode_for(Path("/mnt/c/x/ledger.db")) == "DELETE"
    assert db.journal_mode_for(tmp_path / "ledger.db") == "WAL"


def test_connect_uses_the_delete_journal_on_a_shared_mount(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(wsl, "on_shared_filesystem", lambda path: True)
    conn = db.connect(tmp_path / "ledger.db")
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        conn.close()


def test_connect_switches_a_database_a_windows_session_left_in_wal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "ledger.db"
    db.connect(path).close()
    monkeypatch.setattr(wsl, "on_shared_filesystem", lambda path: True)
    conn = db.connect(path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 1
    finally:
        conn.close()


def test_connect_survives_a_wal_database_another_connection_holds_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "ledger.db"
    db.connect(path).close()
    holder = sqlite3.connect(str(path))
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("BEGIN")
    holder.execute("SELECT count(*) FROM schema_version").fetchall()
    monkeypatch.setattr(wsl, "on_shared_filesystem", lambda path: True)
    try:
        conn = db.connect(path)
        conn.close()
    finally:
        holder.close()


def test_a_journal_error_that_is_not_a_busy_database_still_raises() -> None:
    class Failing:
        def execute(self, sql: str) -> None:
            raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
        db.set_journal_mode(Failing(), Path("x.db"))  # type: ignore[arg-type]


def test_a_busy_journal_switch_is_left_for_the_next_open() -> None:
    class Busy:
        def execute(self, sql: str) -> None:
            raise sqlite3.OperationalError("database is locked")

    db.set_journal_mode(Busy(), Path("x.db"))  # type: ignore[arg-type]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _record(repo: Path, **fields: Any) -> None:
    folder = repo / ".sentinel-swarm"
    folder.mkdir(exist_ok=True)
    (folder / "server.json").write_text(json.dumps(fields), encoding="utf-8")


class Probe:
    def __init__(self) -> None:
        self.asked: list[tuple[str, int]] = []
        self.alive: Any = True

    def __call__(self, other: str, pid: int, run: Any = None) -> bool:
        self.asked.append((other, pid))
        if isinstance(self.alive, Exception):
            raise self.alive
        return bool(self.alive)


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Probe:
    fake = Probe()
    monkeypatch.setattr(wsl, "pid_alive_on", fake)
    return fake


def test_a_live_server_on_the_other_side_refuses_the_lock(
    repo: Path, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wsl, "side", lambda *a, **k: "wsl:Ubuntu")
    _record(repo, side="windows", pid=4242)

    with pytest.raises(lock.LockHeldError, match=r"windows \(pid 4242\).*Stop that run"):
        lock.acquire(repo, run_id=1, server_pid=1)

    assert probe.asked == [("windows", 4242)]
    assert lock.read_lock(repo) is None


def test_the_refusal_says_when_the_other_side_could_not_be_checked(
    repo: Path, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wsl, "side", lambda *a, **k: "windows")
    probe.alive = wsl.CheckFailed("wsl.exe did not run: timed out")
    _record(repo, side="wsl:Ubuntu", pid=77)

    with pytest.raises(lock.LockHeldError, match=r"could not check.*timed out.*counts as live"):
        lock.acquire(repo, run_id=1, server_pid=1)


def test_a_dead_server_record_on_the_other_side_is_cleared_and_the_lock_is_taken(
    repo: Path, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wsl, "side", lambda *a, **k: "wsl:Ubuntu")
    probe.alive = False
    _record(repo, side="windows", pid=4242)

    lock.acquire(repo, run_id=1, server_pid=1)

    assert not (repo / ".sentinel-swarm" / "server.json").exists()
    held = lock.read_lock(repo)
    assert held is not None
    assert held["run_id"] == 1


@pytest.mark.parametrize(
    "record",
    [
        {"side": "wsl:Ubuntu", "pid": 4242},
        {"pid": 4242},
        {"side": "linux", "pid": 4242},
        {"side": "windows", "pid": "4242"},
        {"side": "windows", "pid": True},
        {"side": "windows", "pid": 0},
        {"side": 5, "pid": 4242},
    ],
)
def test_a_record_of_this_side_or_an_unrelated_side_is_ignored(
    repo: Path, probe: Probe, monkeypatch: pytest.MonkeyPatch, record: dict[str, Any]
) -> None:
    monkeypatch.setattr(wsl, "side", lambda *a, **k: "wsl:Ubuntu")
    _record(repo, **record)

    lock.acquire(repo, run_id=1, server_pid=1)

    assert probe.asked == []
    assert (repo / ".sentinel-swarm" / "server.json").exists()


def test_the_run_lock_key_is_the_same_for_both_spellings_of_a_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    monkeypatch.setattr(lock, "repo_identity", lambda root: Path("/mnt/c/Users/x/repo"))
    monkeypatch.setattr(wsl, "host_kind", lambda platform=None, wsl=None: "wsl")
    key = hashlib.sha256(b"C:\\Users\\x\\repo").hexdigest()
    assert lock._lock_path(Path("ignored")).name == f"{key}.json"


def test_a_server_start_refuses_while_the_other_side_runs_one(
    repo: Path, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_ledger import serve
    from swarm_ledger.identity import LedgerError

    monkeypatch.setattr(wsl, "side", lambda *a, **k: "wsl:Ubuntu")
    _record(repo, side="windows", pid=4242)
    spawned: list[Path] = []
    monkeypatch.setattr(lock, "_git_common_dir", lambda root: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(repo))

    for start in (serve.spawn_server, serve.ensure_server):
        with pytest.raises(LedgerError, match=r"windows \(pid 4242\)"):
            start(repo)

    assert spawned == []
    assert serve.main(["--repo", str(repo)]) == 1


def test_a_server_records_its_side(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from swarm_ledger import serve

    assert serve.SERVER_FILE == lock.SERVER_FILE
    monkeypatch.setattr(wsl, "side", lambda *a, **k: "wsl:Ubuntu")
    info = {"side": wsl.side()}
    serve.write_server_info(repo / "server.json", info)
    assert json.loads((repo / "server.json").read_text(encoding="utf-8")) == info


def test_the_restart_fallback_refuses_before_it_claims_an_attempt(
    repo: Path, probe: Probe, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_ledger.hooks import restart
    from swarm_ledger.identity import LedgerError

    monkeypatch.setattr(wsl, "side", lambda *a, **k: "wsl:Ubuntu")
    claimed: list[bool] = []
    monkeypatch.setattr(restart, "claim_restart", lambda *a: claimed.append(True) or True)
    _record(repo, side="windows", pid=4242)

    with pytest.raises(LedgerError, match=r"windows \(pid 4242\)"):
        restart.restart_server(repo, "pre_write", "{}")

    assert claimed == []
