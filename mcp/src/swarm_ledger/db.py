from __future__ import annotations

import sqlite3
import zlib
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

NOW = "strftime('%Y-%m-%dT%H:%M:%fZ','now')"
_SCHEMA_PATH = Path(__file__).parent / "schema.sql"
_GIT_EXCLUDE_LINE = ".sentinel-swarm/"
_GITDIR_PREFIX = "gitdir:"
REGRESSED_REVIEW = '{"regressed": true}'
ADDED_COLUMNS = (
    ("test_runs", "build_command", "TEXT"),
    ("scores", "reason", "TEXT"),
    ("reviews", "handoff_id", "INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT"),
    ("test_runs", "command_parts_json", "TEXT"),
    ("test_runs", "build_parts_json", "TEXT"),
    ("test_runs", "build_exit_code", "INTEGER"),
    ("test_runs", "build_output", "TEXT"),
    ("test_runs", "build_duration_ms", "INTEGER"),
    ("directives", "seen_at", "TEXT"),
    ("directives", "queued_at", "TEXT"),
    ("directives", "queue_note", "TEXT"),
    ("briefs", "model_named_by_user", "INTEGER NOT NULL DEFAULT 0"),
    ("agents", "actual_model", "TEXT"),
    ("agents", "last_resume_at", "TEXT"),
    ("agents", "last_resume_detail", "TEXT"),
    ("agents", "resume_from_id", "TEXT"),
    ("agents", "prior_session_ids", "TEXT"),
    ("agents", "background_tasks", "INTEGER"),
    ("agents", "background_stopped_at", "TEXT"),
    ("files", "no_test_reason", "TEXT"),
    ("briefs", "voided_at", "TEXT"),
    ("wakeups", "paid_by_send", "INTEGER NOT NULL DEFAULT 0"),
    ("change_requests", "accepted_test_run_id", "INTEGER"),
    (
        "attempts",
        "classified_handoff_id",
        "INTEGER REFERENCES handoffs (handoff_id) ON DELETE RESTRICT",
    ),
    ("messages", "type", "TEXT"),
    ("messages", "records_json", "TEXT"),
    ("wakeups", "hold", "INTEGER NOT NULL DEFAULT 0"),
    ("wakeups", "released_at", "TEXT"),
    ("agents", "compact_floor", "INTEGER"),
    ("briefs", "review_of_handoff_id", "INTEGER"),
    ("briefs", "review_reason", "TEXT"),
    ("handoffs", "review_result", "TEXT"),
    ("handoffs", "review_marks_json", "TEXT"),
)


def main_git_dir(repo_root: Path) -> Path:
    git_path = repo_root / ".git"
    if git_path.is_file():
        line = git_path.read_text(encoding="utf-8").strip()
        if line.startswith(_GITDIR_PREFIX):
            gitdir = Path(line[len(_GITDIR_PREFIX) :].strip())
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve()
            for parent in (gitdir, *gitdir.parents):
                if parent.name == ".git":
                    return parent
    return git_path


def ledger_path(repo_root: Path) -> Path:
    return main_git_dir(repo_root).parent / ".sentinel-swarm" / "ledger.db"


def append_git_excludes(repo_root: Path, lines: Sequence[str]) -> list[str]:
    path = main_git_dir(repo_root) / "info" / "exclude"
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [line for line in lines if line not in present]
    if missing:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            if existing and not existing.endswith("\n"):
                handle.write("\n")
            handle.write("".join(line + "\n" for line in missing))
    return missing


def ensure_git_exclude(repo_root: Path) -> bool:
    if not main_git_dir(repo_root).is_dir():
        return False
    return bool(append_git_excludes(repo_root, (_GIT_EXCLUDE_LINE,)))


def dict_rows(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


def in_clause(values: Collection[object]) -> str:
    return ",".join("?" for _ in values)


def row_dict(conn: sqlite3.Connection, table: str, pk_column: str, value: object) -> dict:
    return dict(conn.execute(f"SELECT * FROM {table} WHERE {pk_column} = ?", (value,)).fetchone())


def open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # With max_workers 0 the server runs tool calls on threads and serializes them with a lock.
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    migrate(conn)
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _schema_stamp(script: str) -> int:
    # A 31-bit digest of schema.sql, kept in the database's user_version: it fits the signed
    # 32-bit field, and a ledger an older release made holds 0, so it always migrates once.
    # ADDED_COLUMNS is in the digest because a server still running older code reads the new
    # schema.sql from disk and would otherwise stamp a ledger that lacks the new columns.
    return zlib.crc32((script + repr(ADDED_COLUMNS)).encode("utf-8")) & 0x7FFFFFFF


def migrate(conn: sqlite3.Connection) -> None:
    script = _SCHEMA_PATH.read_text(encoding="utf-8")
    stamp = _schema_stamp(script)
    # Reads only, so an open with nothing to migrate takes no write lock. This is the common
    # case: every hook opens a ledger.
    if conn.execute("PRAGMA user_version").fetchone()[0] == stamp:
        row = _version_row(conn)
        if row is not None:
            if row != 1:
                raise RuntimeError(f"unsupported ledger schema version {row}")
            return
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), "
        "version INTEGER NOT NULL)"
    )
    row = _version_row(conn)
    if row is not None and row != 1:
        raise RuntimeError(f"unsupported ledger schema version {row}")
    # Every statement in schema.sql is IF NOT EXISTS, so this adds new tables to an
    # existing ledger. A column added to an existing table also goes in ADDED_COLUMNS.
    conn.executescript(script)
    for table, column, definition in ADDED_COLUMNS:
        have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            except sqlite3.OperationalError as exc:
                # Another process migrating the same ledger added it first.
                if "duplicate column" not in str(exc):
                    raise
    conn.execute(
        "UPDATE modules SET state = 'approved' WHERE state = 'returned' "
        "AND phase_id IN (SELECT phase_id FROM phases WHERE state = 'approved')"
    )
    conn.execute(
        "UPDATE reviews SET handoff_id = (SELECT MAX(h.handoff_id) FROM handoffs h "
        "WHERE h.file_id = reviews.file_id AND h.created_at <= reviews.created_at) "
        "WHERE kind = 'lead' AND handoff_id IS NULL AND details_json = ?",
        (REGRESSED_REVIEW,),
    )
    conn.execute("INSERT OR IGNORE INTO schema_version (id, version) VALUES (1, 1)")
    conn.execute(f"PRAGMA user_version = {stamp}")


def _version_row(conn: sqlite3.Connection) -> int | None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if exists is None:
        return None
    row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    return None if row is None else row[0]
