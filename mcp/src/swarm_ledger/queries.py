"""SQL the hooks, the watchdog and the watch command share. Stdlib only."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

LIVE_RUN_STATES = "state IN ('active', 'paused')"
REVIEW_RUNNING = (
    "b.voided_at IS NULL AND (EXISTS (SELECT 1 FROM agents r WHERE r.agent_id = "
    "b.acked_by_agent_id AND r.ended_at IS NULL) OR (b.acked_at IS NULL AND (EXISTS (SELECT 1 "
    "FROM agents r WHERE r.run_id = b.run_id AND r.name = b.child_name AND r.ended_at IS NULL) "
    "OR NOT EXISTS (SELECT 1 FROM agents r WHERE r.run_id = b.run_id "
    "AND r.name = b.child_name))))"
)
PARKED = "parked"
PARK_SET = (
    "state_before_park = CASE WHEN state = 'parked' THEN state_before_park ELSE state END, "
    "state = 'parked'"
)
UNPARK_SET = (
    "state = CASE WHEN state = 'parked' THEN COALESCE(state_before_park, 'idle') ELSE state END, "
    "state_before_park = NULL, parked_at = NULL, park_reason = NULL"
)


def logical_state(agent: Mapping[str, Any] | sqlite3.Row) -> str:
    if agent["state"] == PARKED and agent["state_before_park"]:
        return str(agent["state_before_park"])
    return str(agent["state"])


def live_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        f"SELECT * FROM runs WHERE {LIVE_RUN_STATES} ORDER BY run_id DESC LIMIT 1"
    ).fetchone()


def latest_live_oracle(conn: sqlite3.Connection, run_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM agents WHERE run_id = ? AND role = 'oracle' AND ended_at IS NULL "
        "ORDER BY started_at DESC LIMIT 1",
        (run_id,),
    ).fetchone()


def submitted_handoffs(
    conn: sqlite3.Connection, run_id: int, *, unpaused_only: bool = False
) -> list[sqlite3.Row]:
    paused = " AND p.paused_at IS NULL" if unpaused_only else ""
    return conn.execute(
        "SELECT h.handoff_id, f.path, h.review_result, coder.parent_agent_id AS reviewer_id "
        "FROM handoffs h "
        "JOIN files f ON f.file_id = h.file_id "
        "JOIN modules m ON m.module_id = f.module_id "
        "JOIN phases p ON p.phase_id = m.phase_id "
        "LEFT JOIN agents coder ON coder.agent_id = h.agent_id "
        f"WHERE p.run_id = ? AND h.state = 'submitted'{paused} AND NOT EXISTS (SELECT 1 FROM "
        f"briefs b WHERE b.review_of_handoff_id = h.handoff_id AND {REVIEW_RUNNING}) "
        "ORDER BY h.handoff_id",
        (run_id,),
    ).fetchall()


def unread_count(conn: sqlite3.Connection, run_id: int, name: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE run_id = ? AND to_name = ? AND read_at IS NULL",
        (run_id, name),
    ).fetchone()["n"]


USER_DIRECTIVE_SOURCES = ("user_chat", "outside_session", "skill")
DIRECTIVES_RESOLVED_SHOWN = 5


def directive_state(row: Mapping[str, Any] | sqlite3.Row) -> dict[str, Any]:
    # The panel reads a ledger no server has migrated, so the acknowledgement columns can be absent.
    keys = set(row.keys())
    seen_at = row["seen_at"] if "seen_at" in keys else None
    queued_at = row["queued_at"] if "queued_at" in keys else None
    queue_note = row["queue_note"] if "queue_note" in keys else None
    outcome = row["outcome"]
    if row["state"] == "resolved":
        status, at, note = "resolved", row["resolved_at"], row["resolution"]
        outcome = None if outcome == "needs_user" else outcome
    elif outcome == "needs_user":
        status, at, note = "needs_user", row["created_at"], row["resolution"]
    elif queued_at is not None:
        status, at, note = "queued", queued_at, queue_note
    elif seen_at is not None:
        status, at, note = "seen", seen_at, None
    else:
        status, at, note = "unread", row["created_at"], None
    return {
        "directive_id": row["directive_id"],
        "source": row["source"],
        "sender": row["sender_name"],
        "body": row["body"],
        "status": status,
        "at": at or row["created_at"],
        "note": note,
        "outcome": outcome,
    }


def recent_directives(
    conn: sqlite3.Connection, run_id: int, limit: int = DIRECTIVES_RESOLVED_SHOWN
) -> list[dict[str, Any]]:
    marks = ", ".join("?" for _ in USER_DIRECTIVE_SOURCES)
    rows = conn.execute(
        f"SELECT * FROM directives WHERE run_id = ? AND source IN ({marks}) "
        "AND (state = 'open' OR directive_id IN (SELECT directive_id FROM directives "
        f"WHERE run_id = ? AND source IN ({marks}) AND state = 'resolved' "
        "ORDER BY directive_id DESC LIMIT ?)) ORDER BY directive_id",
        (run_id, *USER_DIRECTIVE_SOURCES, run_id, *USER_DIRECTIVE_SOURCES, limit),
    ).fetchall()
    return [directive_state(row) for row in rows]
