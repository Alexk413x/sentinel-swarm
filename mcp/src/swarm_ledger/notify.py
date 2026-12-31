from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence

from .clock import stamp, utcnow
from .db import write_tx

MAX_CHARS = 199


def one_line(text: str, limit: int = MAX_CHARS) -> str:
    flat = " ".join(text.replace("`", "").replace("*", "").split())
    return flat if len(flat) <= limit else flat[: limit - 3].rstrip() + "..."


def push_call(message: str) -> str:
    quoted = json.dumps(message, ensure_ascii=False)
    return f'PushNotification(message={quoted}, status="proactive")'


def record(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    kind: str,
    event_key: str,
    message: str,
    channels: Sequence[str],
    owe_push: bool = True,
) -> dict | None:
    if not channels:
        return None
    cur = conn.execute(
        "INSERT OR IGNORE INTO notifications (run_id, kind, event_key, message, push_owed) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, kind, event_key, one_line(message), 1 if owe_push and "push" in channels else 0),
    )
    if cur.rowcount == 0:
        return None
    row = conn.execute(
        "SELECT * FROM notifications WHERE notification_id = ?", (cur.lastrowid,)
    ).fetchone()
    return dict(row)


def owed(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM notifications WHERE run_id = ? AND push_owed = 1 AND sent_at IS NULL "
            "ORDER BY notification_id",
            (run_id,),
        )
    ]


def mark_sent(conn: sqlite3.Connection, run_id: int, message: str) -> int | None:
    pending = owed(conn, run_id)
    if not pending:
        return None
    wanted = one_line(message)
    match = next((n for n in pending if n["message"] == wanted), pending[0])
    with write_tx(conn):
        conn.execute(
            "UPDATE notifications SET sent_at = ? WHERE notification_id = ?",
            (stamp(utcnow()), match["notification_id"]),
        )
    return match["notification_id"]


def announce(conn: sqlite3.Connection, run_id: int, at: str) -> list[str]:
    rows = conn.execute(
        "SELECT notification_id, message FROM notifications WHERE run_id = ? AND push_owed = 1 "
        "AND sent_at IS NULL AND announced_at IS NULL ORDER BY notification_id",
        (run_id,),
    ).fetchall()
    conn.executemany(
        "UPDATE notifications SET announced_at = ? WHERE notification_id = ?",
        [(at, row["notification_id"]) for row in rows],
    )
    return [
        f"Notification {row['notification_id']} is owed to the user: {push_call(row['message'])}"
        for row in rows
    ]
