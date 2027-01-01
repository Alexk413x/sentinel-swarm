from __future__ import annotations

import re
import sqlite3
from contextlib import suppress
from pathlib import Path

from .queries import LIVE_RUN_STATES

LOG_DIR = "test-runs"
MAX_LOG_BYTES = 5_000_000
MAX_TOTAL_BYTES = 50_000_000
PART_CHARS = 4000
DELETED = "the log of this run is deleted"
_CONTEXT_BEFORE = 10
_CONTEXT_AFTER = 30
_MAX_OTHER_HITS = 10
_HEADER_RE = re.compile(r"_{3,} (.+?) _{3,}$")
_SECTION_END_RE = re.compile(r"(_{3,} .* _{3,}|=+ .* =+)$")


def log_path(db_path: Path, test_run_id: int) -> Path:
    return db_path.parent / LOG_DIR / f"{test_run_id}.log"


def mark(log: Path, label: str) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a+b") as handle:
        if handle.tell():
            handle.seek(-1, 2)
            if handle.read(1) != b"\n":
                handle.write(b"\n")
        handle.write(f"== {label} ==\n".encode())


def read_lines(log: Path) -> list[str] | None:
    try:
        text = log.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.rstrip("\r") for line in lines]


def _trim(log: Path) -> None:
    size = log.stat().st_size
    if size <= MAX_LOG_BYTES:
        return
    with log.open("rb") as handle:
        head = handle.read(MAX_LOG_BYTES // 5)
        handle.seek(size - (MAX_LOG_BYTES - len(head)))
        tail = handle.read()
    head = head[: head.rfind(b"\n") + 1] or head + b"\n"
    tail = tail[tail.find(b"\n") + 1 :]
    dropped = size - len(head) - len(tail)
    log.write_bytes(head + f"== {dropped} bytes left out of the log ==\n".encode() + tail)


def _run_ids(conn: sqlite3.Connection, where: str, *params: object) -> set[int]:
    rows = conn.execute(f"SELECT test_run_id FROM test_runs WHERE {where}", params)
    return {row["test_run_id"] for row in rows}


def _prune(conn: sqlite3.Connection, folder: Path) -> None:
    running = _run_ids(conn, "state = 'running'")
    logs = sorted((int(path.stem), path) for path in folder.glob("*.log") if path.stem.isdecimal())
    total = 0
    for test_run_id, path in reversed(logs):
        total += path.stat().st_size
        if total > MAX_TOTAL_BYTES and test_run_id not in running:
            path.unlink()


def settle_log(conn: sqlite3.Connection, db_path: Path, test_run_id: int) -> None:
    """Bounds a finished run's log, or drops it when its swarm run has already ended."""
    log = log_path(db_path, test_run_id)
    live = conn.execute(
        "SELECT 1 FROM runs WHERE run_id = (SELECT run_id FROM test_runs WHERE test_run_id = ?) "
        f"AND {LIVE_RUN_STATES}",
        (test_run_id,),
    ).fetchone()
    with suppress(OSError):
        if live is None:
            log.unlink(missing_ok=True)
            return
        _trim(log)
        _prune(conn, log.parent)


def delete_run_logs(conn: sqlite3.Connection, db_path: Path, run_id: int) -> None:
    # A running run's log is left to its runner, which drops it once it has read it.
    for test_run_id in _run_ids(conn, "run_id = ? AND state != 'running'", run_id):
        with suppress(OSError):
            log_path(db_path, test_run_id).unlink(missing_ok=True)


def _left_out(first: int, last: int, total: int) -> str:
    gaps = [(1, first - 1), (last + 1, total)]
    return ", ".join(f"{low}-{high}" for low, high in gaps if low <= high)


def _reply(lines: list[str], first: int, last: int, notes: list[str], needle: str = "") -> dict:
    """Lines first..last, counted from 0, as far as PART_CHARS holds them."""
    shown: list[str] = []
    used = 0
    for line in lines[first : last + 1]:
        if not shown and len(line) > PART_CHARS:
            start = max(0, line.find(needle) - PART_CHARS // 2)
            line = line[start : start + PART_CHARS]
            notes.append(f"a line longer than {PART_CHARS} characters is cut")
        if used + len(line) + bool(shown) > PART_CHARS:
            break
        used += len(line) + bool(shown)
        shown.append(line)
    end = first + len(shown)
    result: dict = {
        "output": "\n".join(shown),
        "log_lines": len(lines),
        "from_line": first + 1,
        "to_line": end,
    }
    left_out = _left_out(first + 1, end, len(lines))
    if left_out:
        result["left_out"] = f"lines {left_out}"
    if notes:
        result["note"] = "; ".join(notes)
    return result


def line_range(lines: list[str], from_line: int | None, to_line: int | None) -> dict:
    first = from_line or 1
    if first > len(lines):
        return {"log_lines": len(lines), "note": f"the log ends at line {len(lines)}"}
    return _reply(lines, first - 1, min(to_line or len(lines), len(lines)) - 1, [])


def _section(lines: list[str], find: str) -> int | None:
    names = [find]
    if "::" in find:
        names.append(find.split("::", 1)[1].replace("::", "."))
    titles = [
        (index, match.group(1))
        for index, line in enumerate(lines)
        if (match := _HEADER_RE.match(line))
    ]
    exact = [index for index, title in titles if title in names]
    partial = [index for index, title in titles if any(name in title for name in names)]
    return (exact or partial or [None])[0]


def around(lines: list[str], find: str) -> dict:
    header = _section(lines, find)
    if header is not None:
        last = next(
            (i for i in range(header + 1, len(lines)) if _SECTION_END_RE.match(lines[i])),
            len(lines),
        )
        result = _reply(lines, header, last - 1, [], find)
        if result["to_line"] < last:
            note = f"the section of {find!r} runs to line {last}"
            result["note"] = "; ".join(filter(None, [result.get("note"), note]))
        return result
    hits = [index for index, line in enumerate(lines) if find in line]
    if not hits:
        return {"log_lines": len(lines), "note": f"{find!r} is not in the log"}
    hit = first = hits[0]
    room = PART_CHARS - len(lines[hit])
    while first > max(0, hit - _CONTEXT_BEFORE) and len(lines[first - 1]) + 1 <= room // 2:
        first -= 1
        room -= len(lines[first]) + 1
    others = [str(index + 1) for index in hits[1 : _MAX_OTHER_HITS + 1]]
    notes = [f"also on lines {', '.join(others)}"] if others else []
    return _reply(lines, first, min(hit + _CONTEXT_AFTER, len(lines) - 1), notes, find)
