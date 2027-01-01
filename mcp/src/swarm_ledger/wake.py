from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from .clock import parse_stamp, utcnow
from .db import NOW

HOLD_MAX_MINUTES = 30
_HOLD_EXPIRED = f"strftime('%Y-%m-%dT%H:%M:%fZ','now','-{HOLD_MAX_MINUTES} minutes')"

# Only the Opus leads get the elapsed time: Sonnet can read text appended to a message as a
# possible injection (knowledge/prd/05-sessions.md, "Time signal").
TIMED_ROLES = ("oracle", "manager")

Kind = Literal["send", "resume", "send_or_resume"]
_REF_SUFFIX = re.compile(r"^(.*\S)\s+\[[0-9A-Za-z]+\]$")
AMBIGUOUS_NAME_RULE = (
    "If a SendMessage answers that several agents carry the name, send it again with "
    'to="<name> [<ref>]", the ref of the session listed on this machine, never a Remote '
    "Control one."
)
# A rule for every text below and every one stored in wake_texts: ids, paths, ledger names, and
# tool names only. Text an agent wrote would let the Oracle send its own direction through it.
_FROM_LEDGER = "Wake-up from the ledger: "
WAKE_TEXT = f"{_FROM_LEDGER}call message_inbox, then continue the work that waits on you."
# The wake-up reasons whose pointer holds to that rule.
_LEDGER_POINTER_REASONS = frozenset(
    {
        "attempt_record",
        "cr_accept",
        "cr_complete",
        "cr_open",
        "cr_verify",
        "deferral_propose",
        "departure_decide",
        "handoff_submit",
        "issue_escalate",
        "message_post",
        "module_review",
        "phase_review",
        "return_work",
        "usage_limit_reset",
        "user_stop",
    }
)


def ledger_text(what: str) -> str:
    return f"{_FROM_LEDGER}{what}"


def review_waits(handoff: Mapping[str, Any] | sqlite3.Row) -> str:
    if handoff["review_result"] == "no change":
        return (
            f"handoff {handoff['handoff_id']} for {handoff['path']} is reviewed with no "
            "change; approve or return_work it."
        )
    return (
        f"handoff {handoff['handoff_id']} for {handoff['path']} waits for your review; score it "
        "with score_record, then approve or return_work it."
    )


def unread_waits(count: int) -> str:
    return f"you have {count} unread message(s); call message_inbox."


def pointer_of(wakeup: Mapping[str, Any] | sqlite3.Row) -> str | None:
    if wakeup["reason"] not in _LEDGER_POINTER_REASONS:
        return None
    return " ".join(str(wakeup["pointer"]).split())


def allow_text(conn: sqlite3.Connection, run_id: int, session_name: str, text: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO wake_texts (run_id, session_name, text) VALUES (?, ?, ?)",
        (run_id, session_name, text),
    )


def text_allowed(conn: sqlite3.Connection, run_id: int, session_name: str, text: str) -> bool:
    found = conn.execute(
        "SELECT 1 FROM wake_texts WHERE run_id = ? AND session_name = ? AND text = ?",
        (run_id, session_name, text),
    ).fetchone()
    return found is not None


def latest_texts(conn: sqlite3.Connection, run_id: int, session_name: str) -> list[str]:
    rows = conn.execute(
        "SELECT text FROM wake_texts WHERE run_id = ? AND session_name = ? "
        "ORDER BY wake_text_id DESC LIMIT 3",
        (run_id, session_name),
    ).fetchall()
    return [row["text"] for row in rows]


@dataclass(frozen=True)
class Delivery:
    kind: Kind
    target: str
    send: str | None
    resume: str

    @property
    def next(self) -> str:
        if self.kind == "send" and self.send is not None:
            return self.send
        if self.kind == "send_or_resume" and self.send is not None:
            return f"{self.send}, or {self.resume} if that session is not running"
        return self.resume


def time_signal(
    conn: sqlite3.Connection, run_id: int | None, now: datetime | None = None
) -> str | None:
    run = conn.execute(
        "SELECT started_at, settings_json FROM runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    started = parse_stamp(run["started_at"]) if run is not None else None
    if run is None or started is None:
        return None
    elapsed = max(0, int(((now or utcnow()) - started).total_seconds()))
    try:
        budget = json.loads(run["settings_json"] or "{}").get("time_budget_minutes")
    except (ValueError, AttributeError):
        budget = None
    if isinstance(budget, int) and budget > 0:
        return f"elapsed {elapsed}s / {budget * 60}s"
    return f"elapsed {elapsed}s"


def signal_for(
    conn: sqlite3.Connection, agent_id: str | None, now: datetime | None = None
) -> str | None:
    agent = conn.execute(
        "SELECT run_id, role FROM agents WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    if agent is None or agent["role"] not in TIMED_ROLES:
        return None
    return time_signal(conn, agent["run_id"], now)


def timed(text: str, signal: str | None) -> str:
    return f"{text} {signal}" if text and signal else text


def _calls(wakeup: Mapping[str, Any], signal: str | None = None) -> tuple[str | None, str]:
    session_name = wakeup.get("to_session_name")
    send = None
    if session_name:
        pointer = timed(str(wakeup.get("pointer") or ""), signal)
        message = f", message={json.dumps(pointer, ensure_ascii=False)}" if pointer else ""
        send = f"SendMessage(to={json.dumps(session_name)}{message})"
    return send, f"agent_resume(target_name={json.dumps(wakeup['to_name'])})"


def wake_call(session_name: str, text: str = WAKE_TEXT) -> str:
    message = json.dumps(text, ensure_ascii=False)
    return f"SendMessage(to={json.dumps(session_name)}, message={message})"


def mod_step(wakeup: Mapping[str, Any]) -> str:
    return (
        f"Nothing to call: the sentinel-swarm mod wakes {wakeup['to_name']} for you. "
        "Your Stop hook names a call only if that wake-up is not delivered."
    )


def route_wakeup(
    wakeup: Mapping[str, Any], *, live: bool | None, signal: str | None = None
) -> Delivery:
    send, resume = _calls(wakeup, signal)
    target = str(wakeup["to_name"])
    if send is None or live is False:
        return Delivery("resume", target, send, resume)
    return Delivery("send" if live else "send_or_resume", target, send, resume)


def descendants_working(
    conn: sqlite3.Connection, agent_id: str, excluding: str | None = None
) -> bool:
    # A returned Coder keeps the handed_up state while it reworks the file.
    found = conn.execute(
        "WITH RECURSIVE below(agent_id) AS ("
        "SELECT agent_id FROM agents WHERE parent_agent_id = ? "
        "UNION SELECT a.agent_id FROM agents a JOIN below b ON a.parent_agent_id = b.agent_id) "
        "SELECT 1 FROM agents a WHERE a.agent_id IN (SELECT agent_id FROM below) "
        "AND a.agent_id IS NOT ? "
        "AND a.ended_at IS NULL AND (a.state = 'working' OR (a.state = 'handed_up' "
        "AND EXISTS (SELECT 1 FROM files f WHERE f.file_id = a.file_id "
        "AND f.state = 'returned'))) "
        "AND NOT EXISTS (SELECT 1 FROM file_waits w WHERE w.agent_id = a.agent_id "
        "AND w.closed_at IS NULL) "
        "AND NOT EXISTS (SELECT 1 FROM permission_requests p WHERE p.agent_id = a.agent_id "
        f"AND p.state = 'open' AND p.expires_at > {NOW}) LIMIT 1",
        (agent_id, excluding),
    ).fetchone()
    return found is not None


def waits_on_others(conn: sqlite3.Connection, run_id: int, agent_id: str) -> bool:
    """True when the agent has work running below it and nothing is about to reach it."""
    if conn.execute(
        "SELECT 1 FROM wakeups WHERE to_agent_id = ? AND sent_at IS NULL AND hold != 1 "
        "UNION ALL SELECT 1 FROM permission_requests WHERE agent_id = ? AND state = 'open' "
        f"AND expires_at > {NOW} "
        "UNION ALL SELECT 1 FROM test_runs WHERE agent_id = ? AND state = 'running' "
        "UNION ALL SELECT 1 FROM directives d JOIN agents a ON a.run_id = d.run_id "
        "WHERE d.run_id = ? AND a.agent_id = ? AND a.role = 'oracle' "
        "AND d.state = 'open' AND d.outcome = 'needs_user' LIMIT 1",
        (agent_id, agent_id, agent_id, run_id, agent_id),
    ).fetchone():
        return False
    if descendants_working(conn, agent_id):
        return True
    starting = conn.execute(
        "SELECT 1 FROM agents WHERE parent_agent_id = ? AND ended_at IS NULL "
        "AND state = 'registered' "
        "UNION ALL SELECT 1 FROM spawn_queue WHERE parent_agent_id = ? AND state = 'queued' "
        "LIMIT 1",
        (agent_id, agent_id),
    ).fetchone()
    return starting is not None


def release_held(conn: sqlite3.Connection) -> None:
    """Releases each held wake-up whose reader has no working descendant or whose hold expired,
    and settles one whose handoff no longer waits. Runs in the caller's write transaction."""
    conn.execute(
        f"UPDATE wakeups SET sent_at = {NOW} WHERE hold > 0 AND sent_at IS NULL "
        "AND reason = 'handoff_submit' AND NOT EXISTS (SELECT 1 FROM handoffs h "
        "WHERE h.agent_id = wakeups.from_agent_id AND h.state = 'submitted')"
    )
    held = conn.execute(
        f"SELECT wakeup_id, to_agent_id, created_at <= {_HOLD_EXPIRED} AS expired "
        "FROM wakeups WHERE hold = 1 AND sent_at IS NULL"
    ).fetchall()
    for row in held:
        if row["expired"] or not descendants_working(conn, row["to_agent_id"]):
            conn.execute(
                f"UPDATE wakeups SET hold = 2, released_at = {NOW} WHERE wakeup_id = ?",
                (row["wakeup_id"],),
            )


def absorb_held(conn: sqlite3.Connection, to_agent_id: str, wakeup_id: int) -> None:
    """Folds the reader's held wake-ups into one that wakes it now, so it wakes once."""
    rows = conn.execute(
        "SELECT wakeup_id, reason, pointer FROM wakeups WHERE to_agent_id = ? AND hold > 0 "
        "AND sent_at IS NULL AND wakeup_id != ? ORDER BY wakeup_id",
        (to_agent_id, wakeup_id),
    ).fetchall()
    for row in rows:
        # The inbox names every waiting message, so only other pointers are carried over.
        if row["reason"] != "message_post":
            conn.execute(
                "UPDATE wakeups SET pointer = pointer || ' ' || ? WHERE wakeup_id = ?",
                (row["pointer"], wakeup_id),
            )
        conn.execute(f"UPDATE wakeups SET sent_at = {NOW} WHERE wakeup_id = ?", (row["wakeup_id"],))


def held_step(name: str) -> str:
    return (
        f"Nothing to call: the ledger holds this wake-up until the agents working below "
        f"{name} stop, at most {HOLD_MAX_MINUTES} minutes."
    )


def bare_session_name(to: str) -> str:
    match = _REF_SUFFIX.match(to.strip())
    return match.group(1) if match else to.strip()
