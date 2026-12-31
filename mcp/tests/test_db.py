from __future__ import annotations

import multiprocessing
import os
import sqlite3
from pathlib import Path

import pytest

from swarm_ledger.db import connect, ensure_git_exclude, ledger_path, write_tx

EXPECTED_TABLES = {
    "runs",
    "phases",
    "modules",
    "files",
    "agents",
    "briefs",
    "reviews",
    "scores",
    "issues",
    "change_requests",
    "test_runs",
    "guidelines",
    "departures",
    "departure_decisions",
    "versions",
    "messages",
    "directives",
    "agent_events",
    "wakeups",
    "watchdog_findings",
    "schema_version",
}


def test_connect_creates_file_and_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    try:
        assert db_path.exists()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        tables = {row["name"] for row in rows}
        assert tables >= EXPECTED_TABLES
        version = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()[0]
        assert version == 1
    finally:
        conn.close()


def test_connect_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    connect(db_path).close()
    conn = connect(db_path)
    try:
        version = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()[0]
        assert version == 1
    finally:
        conn.close()


def test_connect_adds_a_missing_table_to_an_existing_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    conn.execute("DROP TABLE permission_requests")
    # A ledger an older release made has no schema stamp, so it migrates on its next open.
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = connect(db_path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        assert "permission_requests" in {row["name"] for row in rows}
    finally:
        conn.close()


def test_a_second_open_runs_no_schema_script_and_takes_no_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ledger.db"
    connect(db_path).close()
    executed: list[str] = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(executed.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    connect(db_path).close()
    writes = [
        sql
        for sql in executed
        if sql.lstrip().upper().startswith(("CREATE", "INSERT", "BEGIN", "UPDATE", "DELETE"))
        or "user_version =" in sql
    ]
    assert writes == []


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_connect_adds_a_missing_column_to_an_existing_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    conn.execute("ALTER TABLE test_runs DROP COLUMN build_command")
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = connect(db_path)
    try:
        assert "build_command" in _columns(conn, "test_runs")
    finally:
        conn.close()


def test_connect_adds_the_classified_handoff_column(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    conn.execute("ALTER TABLE attempts DROP COLUMN classified_handoff_id")
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = connect(db_path)
    try:
        assert "classified_handoff_id" in _columns(conn, "attempts")
    finally:
        conn.close()


def test_connect_adds_the_directive_acknowledgement_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    for column in ("seen_at", "queued_at", "queue_note"):
        conn.execute(f"ALTER TABLE directives DROP COLUMN {column}")
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = connect(db_path)
    try:
        assert {"seen_at", "queued_at", "queue_note"} <= _columns(conn, "directives")
    finally:
        conn.close()


def _module_with_state(conn: sqlite3.Connection, phase_state: str, module_state: str) -> int:
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute(
        "INSERT INTO runs (run_id, prd, state) VALUES (1, 'x', 'active') "
        "ON CONFLICT (run_id) DO NOTHING"
    )
    phase_id = conn.execute(
        "INSERT INTO phases (run_id, name, ordinal, state) "
        "VALUES (1, ?, (SELECT COUNT(*) + 1 FROM phases), ?)",
        (f"p-{phase_state}-{module_state}", phase_state),
    ).lastrowid
    module_id = conn.execute(
        "INSERT INTO modules (phase_id, name, state) VALUES (?, 'm', ?)", (phase_id, module_state)
    ).lastrowid
    assert module_id is not None
    return module_id


def test_migrate_approves_the_returned_modules_of_an_approved_phase(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    stale = _module_with_state(conn, "approved", "returned")
    working = _module_with_state(conn, "working", "returned")
    planned = _module_with_state(conn, "approved", "planned")
    conn.execute("PRAGMA user_version = 0")
    conn.close()

    for _ in range(2):
        conn = connect(db_path)
        states = {row["module_id"]: row["state"] for row in conn.execute("SELECT * FROM modules")}
        conn.execute("PRAGMA user_version = 0")
        conn.close()

        assert states == {stale: "approved", working: "returned", planned: "planned"}


def test_new_ledger_has_the_session_columns(tmp_path: Path) -> None:
    conn = connect(tmp_path / "ledger.db")
    try:
        assert {"session_name", "bg_id"} <= _columns(conn, "agents")
    finally:
        conn.close()


def test_write_tx_commits(tmp_path: Path) -> None:
    conn = connect(tmp_path / "ledger.db")
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO agent_events (agent_id, to_state) VALUES (?, ?)",
                ("agent-1", "working"),
            )
        row = conn.execute("SELECT COUNT(*) AS n FROM agent_events").fetchone()
        assert row["n"] == 1
    finally:
        conn.close()


def test_write_tx_rolls_back_on_exception(tmp_path: Path) -> None:
    conn = connect(tmp_path / "ledger.db")
    try:
        with pytest.raises(ValueError), write_tx(conn):
            conn.execute(
                "INSERT INTO agent_events (agent_id, to_state) VALUES (?, ?)",
                ("agent-1", "working"),
            )
            raise ValueError("boom")
        row = conn.execute("SELECT COUNT(*) AS n FROM agent_events").fetchone()
        assert row["n"] == 0
    finally:
        conn.close()


def test_agents_unique_live_name_allows_one_live_agent_per_name(tmp_path: Path) -> None:
    conn = connect(tmp_path / "ledger.db")
    try:
        with write_tx(conn):
            conn.execute(
                "INSERT INTO agents (agent_id, name, role, state) VALUES (?, ?, ?, ?)",
                ("a1", "coder-1", "coder", "working"),
            )

        with pytest.raises(sqlite3.IntegrityError), write_tx(conn):
            conn.execute(
                "INSERT INTO agents (agent_id, name, role, state) VALUES (?, ?, ?, ?)",
                ("a2", "coder-1", "coder", "working"),
            )

        with write_tx(conn):
            conn.execute(
                "UPDATE agents SET ended_at = ? WHERE agent_id = ?",
                ("2026-01-01T00:00:00.000Z", "a1"),
            )

        with write_tx(conn):
            conn.execute(
                "INSERT INTO agents (agent_id, name, role, state) VALUES (?, ?, ?, ?)",
                ("a3", "coder-1", "coder", "working"),
            )

        row = conn.execute(
            "SELECT COUNT(*) AS n FROM agents WHERE name = ?", ("coder-1",)
        ).fetchone()
        assert row["n"] == 2
    finally:
        conn.close()


def test_ledger_path_resolves_worktree_to_main_checkout(tmp_path: Path) -> None:
    main_root = tmp_path / "main"
    (main_root / ".git").mkdir(parents=True)
    wt_root = tmp_path / "wt"
    wt_root.mkdir()
    (wt_root / ".git").write_text(
        f"gitdir: {main_root / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8"
    )

    main_ledger = ledger_path(main_root)
    wt_ledger = ledger_path(wt_root)

    assert main_ledger == main_root / ".sentinel-swarm" / "ledger.db"
    assert wt_ledger == main_ledger


def test_ensure_git_exclude_adds_line_once(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()

    ensure_git_exclude(tmp_path)
    ensure_git_exclude(tmp_path)

    exclude_path = tmp_path / ".git" / "info" / "exclude"
    contents = exclude_path.read_text(encoding="utf-8")
    assert contents.count(".sentinel-swarm/") == 1


def _insert_events(args: tuple[str, int]) -> None:
    db_path, count = args
    conn = connect(Path(db_path))
    try:
        for i in range(count):
            with write_tx(conn):
                conn.execute(
                    "INSERT INTO agent_events (agent_id, from_state, to_state, reason) "
                    "VALUES (?, ?, ?, ?)",
                    (f"agent-{os.getpid()}", "idle", "working", f"event-{i}"),
                )
    finally:
        conn.close()


def test_agent_events_survive_concurrent_writers(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    connect(db_path).close()

    ctx = multiprocessing.get_context("spawn")
    jobs = [(str(db_path), 50) for _ in range(8)]
    with ctx.Pool(processes=8) as pool:
        pool.map(_insert_events, jobs)

    conn = connect(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) AS n FROM agent_events").fetchone()
        assert row["n"] == 400
    finally:
        conn.close()


def test_connect_adds_the_background_task_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    conn.execute("ALTER TABLE agents DROP COLUMN background_tasks")
    conn.execute("ALTER TABLE agents DROP COLUMN background_stopped_at")
    conn.execute("PRAGMA user_version = 0")
    conn.close()
    conn = connect(db_path)
    try:
        assert {"background_tasks", "background_stopped_at"} <= _columns(conn, "agents")
    finally:
        conn.close()
