from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Callable

from . import permission, transcript
from .clock import parse_stamp, stamp, utcnow
from .db import ledger_path, open_readonly
from .lock import pid_alive
from .paths import config_dir
from .queries import recent_directives

ROLE_ORDER = {"oracle": 0, "manager": 1, "lead": 2, "coder": 3, "driver": 4}
SUMMARY_CHARS = 90
MESSAGES_SHOWN = 100
MESSAGE_CHARS = 4000
OWN_COLUMN = {"manager": "phase_id", "lead": "module_id", "coder": "file_id"}
STATUS_STATES = {
    "done": ("approved", "superseded"),
    "active": ("working", "handed_up", "claimed", "returned"),
    "problem": ("incomplete", "released"),
}
ATTENTION_FINDINGS = ("needs_user", "run_stalled")
ALL_BRIEFS = "*"


def live_sessions(sessions_dir: Path | None = None) -> dict[str, dict]:
    folder = sessions_dir or config_dir() / "sessions"
    found: dict[str, dict] = {}
    try:
        files = sorted(folder.glob("*.json"))
    except OSError:
        return found
    for path in files:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("sessionId"), str):
            continue
        pid = entry.get("pid")
        if not isinstance(pid, int) or not pid_alive(pid):
            continue
        found[entry["sessionId"]] = entry
    return found


def _names(conn: sqlite3.Connection, table: str, run_id: int) -> dict[int | None, str]:
    if table == "phases":
        sql = "SELECT phase_id AS k, name AS v FROM phases WHERE run_id = ?"
    elif table == "modules":
        sql = (
            "SELECT m.module_id AS k, m.name AS v FROM modules m "
            "JOIN phases p ON p.phase_id = m.phase_id WHERE p.run_id = ?"
        )
    else:
        sql = (
            "SELECT f.file_id AS k, f.path AS v FROM files f JOIN modules m "
            "ON m.module_id = f.module_id JOIN phases p ON p.phase_id = m.phase_id "
            "WHERE p.run_id = ?"
        )
    return {row["k"]: row["v"] for row in conn.execute(sql, (run_id,))}


def _counts(conn: sqlite3.Connection, sql: str, run_id: int) -> dict[str, int]:
    try:
        return {row[0]: row[1] for row in conn.execute(sql, (run_id,))}
    except sqlite3.Error:
        return {}


def _status(state: str) -> str:
    for status, states in STATUS_STATES.items():
        if state in states:
            return status
    return "waiting"


def _combine(statuses: list[str]) -> str:
    if all(status == "done" for status in statuses):
        return "done"
    if all(status == "waiting" for status in statuses):
        return "waiting"
    return "active"


def _task_lists(
    conn: sqlite3.Connection, run: sqlite3.Row, agents: list[dict], brief: str | None
) -> Callable[[dict], tuple[dict | None, list[dict]]]:
    run_id = run["run_id"]
    phases = conn.execute(
        "SELECT phase_id, name, state FROM phases WHERE run_id = ? ORDER BY ordinal, phase_id",
        (run_id,),
    ).fetchall()
    modules = conn.execute(
        "SELECT m.module_id, m.phase_id, m.name, m.state FROM modules m "
        "JOIN phases p ON p.phase_id = m.phase_id WHERE p.run_id = ? ORDER BY m.module_id",
        (run_id,),
    ).fetchall()
    files = conn.execute(
        "SELECT f.file_id, f.module_id, f.path, f.state FROM files f "
        "JOIN modules m ON m.module_id = f.module_id JOIN phases p ON p.phase_id = m.phase_id "
        "WHERE p.run_id = ? ORDER BY f.file_id",
        (run_id,),
    ).fetchall()
    owners: dict[tuple[str, int], list[str]] = {}
    for agent in sorted(agents, key=lambda a: a["started_at"] or ""):
        column = OWN_COLUMN.get(agent["role"])
        if column and agent.get(column) is not None:
            owners.setdefault((column, agent[column]), []).append(agent["name"])
    briefs = _latest_by_subject(
        conn,
        "SELECT phase_id, module_id, file_id, child_role, body FROM briefs "
        "WHERE run_id = ? AND voided_at IS NULL AND body != '' ORDER BY brief_id",
        run_id,
    )
    goals: dict[int, str] = (
        {
            row["phase_id"]: row["goal"]
            for row in conn.execute(
                "SELECT g.phase_id, g.goal FROM phase_goals g "
                "JOIN phases p ON p.phase_id = g.phase_id WHERE p.run_id = ?",
                (run_id,),
            )
        }
        if _has_table(conn, "phase_goals")
        else {}
    )
    reviews = _latest_by_subject(
        conn,
        "SELECT r.phase_id, r.module_id, r.file_id, r.kind, r.outcome, r.notes FROM reviews r "
        "JOIN agents a ON a.agent_id = r.reviewer_agent_id "
        "WHERE a.run_id = ? AND r.outcome IS NOT NULL ORDER BY r.review_id",
        run_id,
    )

    file_status = {f["file_id"]: _status(f["state"]) for f in files}
    module_status = {
        m["module_id"]: _combine(
            [_status(m["state"])]
            + [
                file_status[f["file_id"]]
                for f in files
                if f["module_id"] == m["module_id"] and f["state"] != "superseded"
            ]
        )
        for m in modules
    }
    phase_status = {
        p["phase_id"]: _combine(
            [_status(p["state"])]
            + [module_status[m["module_id"]] for m in modules if m["phase_id"] == p["phase_id"]]
        )
        for p in phases
    }
    status_of = {"phase_id": phase_status, "module_id": module_status, "file_id": file_status}

    def shows(task_id: str) -> bool:
        return brief in (ALL_BRIEFS, task_id)

    def item(column: str, key: int, name: str, state: str, path: str | None = None) -> dict:
        found = briefs.get((column, key))
        review = reviews.get((column, key))
        body = found["body"] if found is not None else None
        if body is None and column == "phase_id":
            body = goals.get(key)
        return {
            "id": f"{column}:{key}",
            "name": name,
            "path": path,
            "state": state,
            "status": status_of[column][key],
            "owners": owners.get((column, key), []),
            "summary": _summary(body),
            "has_brief": bool(body),
            "brief": body if shows(f"{column}:{key}") else None,
            "review": None
            if review is None
            else {"kind": review["kind"], "outcome": review["outcome"], "notes": review["notes"]},
        }

    by_subject = {
        **{
            ("phase_id", p["phase_id"]): item("phase_id", p["phase_id"], p["name"], p["state"])
            for p in phases
        },
        **{
            ("module_id", m["module_id"]): item("module_id", m["module_id"], m["name"], m["state"])
            for m in modules
        },
        **{
            ("file_id", f["file_id"]): item(
                "file_id", f["file_id"], _file_name(f["path"]), f["state"], f["path"]
            )
            for f in files
        },
    }
    under = {
        "oracle": [("phase_id", p["phase_id"]) for p in phases],
        "manager": [("module_id", m["module_id"], m["phase_id"]) for m in modules],
        "lead": [
            ("file_id", f["file_id"], f["module_id"]) for f in files if f["state"] != "superseded"
        ],
    }
    scope = {"manager": "phase_id", "lead": "module_id"}
    whole_run = {
        "id": f"run:{run['run_id']}",
        "name": "all phases",
        "path": None,
        "state": run["state"],
        "status": _combine(list(phase_status.values())) if phase_status else "waiting",
        "owners": [],
        "summary": None,
        "has_brief": bool(run["outcome"] or run["prd"]),
        "brief": (run["outcome"] or run["prd"]) if shows(f"run:{run['run_id']}") else None,
        "review": None,
    }

    def tasks(agent: dict) -> tuple[dict | None, list[dict]]:
        role = agent["role"]
        column = OWN_COLUMN.get(role)
        own = by_subject.get((column, agent.get(column))) if column else None
        if role == "oracle":
            own = whole_run
        waiting = [
            by_subject[(entry[0], entry[1])]
            for entry in under.get(role, [])
            if (len(entry) == 2 or entry[2] == agent.get(scope[role]))
            and not owners.get((entry[0], entry[1]))
        ]
        return own, waiting

    return tasks


def _latest_by_subject(
    conn: sqlite3.Connection, sql: str, run_id: int
) -> dict[tuple[str, int], sqlite3.Row]:
    latest: dict[tuple[str, int], sqlite3.Row] = {}
    try:
        rows = conn.execute(sql, (run_id,)).fetchall()
    except sqlite3.Error:
        return latest
    for row in rows:
        for column in ("file_id", "module_id", "phase_id"):
            if row[column] is not None:
                latest[(column, row[column])] = row
                break
    return latest


def _file_name(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or path


def _summary(body: str | None) -> str | None:
    if not body:
        return None
    for line in body.splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        text = text.removeprefix("Goal:").strip()
        sentence = text.split(". ", 1)[0].rstrip(".")
        return sentence if len(sentence) <= SUMMARY_CHARS else sentence[: SUMMARY_CHARS - 1] + "…"
    return None


def agent_todos(session_id: str, tasks_dir: Path | None = None) -> list[dict]:
    folder = (tasks_dir or config_dir() / "tasks") / session_id
    found: list[dict] = []
    for path in folder.glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("subject"), str):
            continue
        if entry.get("status") not in ("pending", "in_progress", "completed"):
            continue
        found.append(
            {"id": str(entry.get("id")), "subject": entry["subject"], "status": entry["status"]}
        )

    def order(todo: dict) -> tuple:
        ident = todo["id"]
        return (0, int(ident), "") if ident.isdigit() else (1, 0, ident)

    return sorted(found, key=order)


def _session_state(agent: dict, sessions: dict[str, dict], by_name: dict[str, dict]) -> str | None:
    if agent["ended_at"] is not None:
        return None
    entry = sessions.get(agent["agent_id"]) or by_name.get(agent.get("session_name") or "")
    if entry is None:
        return "gone"
    status = str(entry.get("status") or "").lower()
    return status if status in ("busy", "idle") else "running"


def snapshot(
    conn: sqlite3.Connection,
    sessions: dict[str, dict],
    run_id: int | None = None,
    waiting: frozenset[str] = frozenset(),
    detail: str | None = None,
    brief: str | None = None,
    todos: bool = False,
    messages: bool = False,
) -> dict:
    rows = conn.execute(
        "SELECT * FROM runs WHERE ? IS NULL OR run_id = ? ORDER BY run_id DESC",
        (run_id, run_id),
    ).fetchall()
    newest = conn.execute("SELECT MAX(run_id) FROM runs").fetchone()[0]
    return {
        "runs": [
            {
                **_run_snapshot(
                    conn,
                    sessions,
                    run,
                    waiting,
                    detail,
                    brief,
                    todos=todos,
                    read_todos=run["ended_at"] is None or run["run_id"] == newest,
                ),
                "messages": _messages(conn, run["run_id"]) if messages else None,
            }
            for run in rows
        ]
    }


def _messages(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    """The run's newest messages between agents, and its directives, newest first."""
    rows = conn.execute(
        "SELECT 'm' || message_id AS id, from_name AS sender, to_name AS receiver, body, "
        "created_at, read_at IS NULL AS unread FROM messages WHERE run_id = ? "
        "UNION ALL SELECT 'd' || directive_id, COALESCE(sender_name, source), 'oracle', body, "
        "created_at, state = 'open' FROM directives WHERE run_id = ? "
        "ORDER BY created_at DESC, id DESC LIMIT ?",
        (run_id, run_id, MESSAGES_SHOWN),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "from": row["sender"],
            "to": row["receiver"],
            "body": row["body"][:MESSAGE_CHARS],
            "at": row["created_at"],
            "unread": bool(row["unread"]),
        }
        for row in rows
    ]


def _run_snapshot(
    conn: sqlite3.Connection,
    sessions: dict[str, dict],
    run: sqlite3.Row,
    waiting: frozenset[str],
    detail: str | None,
    brief: str | None,
    todos: bool,
    read_todos: bool,
) -> dict:
    run_id = run["run_id"]
    started = parse_stamp(run["started_at"])
    ended = parse_stamp(run["ended_at"]) if run["ended_at"] else None
    elapsed = int(((ended or utcnow()) - started).total_seconds()) if started else None

    phases = _names(conn, "phases", run_id)
    modules = _names(conn, "modules", run_id)
    files = _names(conn, "files", run_id)
    owed = _counts(
        conn,
        "SELECT to_agent_id, COUNT(*) FROM wakeups WHERE run_id = ? AND sent_at IS NULL "
        "GROUP BY to_agent_id",
        run_id,
    )
    unread = _counts(
        conn,
        "SELECT to_name, COUNT(*) FROM messages WHERE run_id = ? AND read_at IS NULL "
        "GROUP BY to_name",
        run_id,
    )
    testing = _counts(
        conn,
        "SELECT agent_id, COUNT(*) FROM test_runs WHERE run_id = ? AND state = 'running' "
        "GROUP BY agent_id",
        run_id,
    )
    by_name = {
        str(entry["name"]): entry
        for entry in sessions.values()
        if isinstance(entry.get("name"), str)
    }

    nodes: dict[str, dict] = {}
    rows = [dict(row) for row in conn.execute("SELECT * FROM agents WHERE run_id = ?", (run_id,))]
    queued = _queued_children(conn, run_id, {a["name"] for a in rows if a["ended_at"] is None})
    tasks = _task_lists(conn, run, rows + queued, brief)
    for agent in rows + queued:
        own_task, unowned = tasks(agent)
        is_queued = agent["state"] == "queued"
        live = not is_queued and agent["ended_at"] is None
        path = agent.get("transcript_path")
        asks = live and bool({agent["agent_id"], agent.get("session_name")} & waiting)
        session = None if is_queued else _session_state(agent, sessions, by_name)
        nodes[agent["agent_id"]] = {
            "agent_id": None if is_queued else agent["agent_id"],
            "name": agent["name"],
            "role": agent["role"],
            "model": None
            if is_queued
            else (
                (agent.get("actual_model") if agent["ended_at"] else None)
                or transcript.answering_model(path)
                or agent.get("actual_model")
            ),
            "effort": agent.get("effort"),
            "state": agent["state"],
            "queued": is_queued,
            "session_name": agent.get("session_name"),
            "transcript_path": agent.get("transcript_path"),
            "session": session,
            "testing": live and agent["agent_id"] in testing,
            "background": (agent.get("background_tasks") or 0)
            if session not in (None, "gone")
            else 0,
            "parked": agent.get("parked_at") is not None,
            "park_reason": agent.get("park_reason"),
            "ended_at": agent["ended_at"],
            "end_reason": agent.get("end_reason"),
            "phase": phases.get(agent.get("phase_id")),
            "module": modules.get(agent.get("module_id")),
            "file": files.get(agent.get("file_id")),
            "activity": agent.get("current_activity"),
            "heartbeat_at": agent.get("last_heartbeat_at"),
            "started_at": agent["started_at"],
            "owed": owed.get(agent["agent_id"], 0),
            "unread": unread.get(agent["name"], 0),
            "task": own_task,
            "tasks": unowned,
            "todos": None
            if not todos
            else agent_todos(agent["agent_id"])
            if read_todos and not is_queued
            else [],
            "request": transcript.pending_request(path) if asks else None,
            "recent": transcript.recent_activity(path) if agent["agent_id"] == detail else None,
            "children": [],
        }

    roots: list[dict] = []
    for agent in rows + queued:
        node = nodes[agent["agent_id"]]
        parent = nodes.get(agent.get("parent_agent_id") or "")
        (parent["children"] if parent is not None else roots).append(node)

    def order(node: dict) -> tuple:
        return (ROLE_ORDER.get(node["role"], 9), node["started_at"] or "")

    def sort(level: list[dict]) -> None:
        level.sort(key=order)
        for node in level:
            sort(node["children"])

    sort(roots)
    started = [n for n in nodes.values() if not n["queued"]]
    live = [n for n in started if n["ended_at"] is None]
    return {
        "run": {
            "run_id": run_id,
            "state": run["state"],
            "outcome": run["outcome"],
            "branch": run["branch"],
            "started_at": run["started_at"],
            "ended_at": run["ended_at"],
            "elapsed_s": elapsed,
        },
        "agents": roots,
        "counts": {
            "live": len(live),
            "working": sum(1 for n in live if n["state"] == "working"),
            "parked": sum(1 for n in live if n["parked"] or n["state"] == "parked"),
            "gone": sum(
                1
                for n in live
                if n["session"] == "gone" and not n["parked"] and n["state"] != "parked"
            ),
            "queued": len(queued),
            "ended": len(started) - len(live),
        },
        "waiting": _waiting(conn, run),
        "directives": recent_directives(conn, run_id),
    }


def _queued_children(conn: sqlite3.Connection, run_id: int, live_names: set[str]) -> list[dict]:
    try:
        rows = conn.execute(
            "SELECT q.queue_id, q.child_name, q.role, q.parent_agent_id, q.reason, q.queued_at, "
            "b.model, b.effort, b.phase_id, b.module_id, b.file_id FROM spawn_queue q "
            "JOIN briefs b ON b.brief_id = q.brief_id "
            "WHERE q.run_id = ? AND q.state = 'queued' ORDER BY q.queue_id",
            (run_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [
        {
            "agent_id": f"queue:{row['queue_id']}",
            "name": row["child_name"],
            "role": row["role"],
            "model": row["model"],
            "effort": row["effort"],
            "state": "queued",
            "parent_agent_id": row["parent_agent_id"],
            "phase_id": row["phase_id"],
            "module_id": row["module_id"],
            "file_id": row["file_id"],
            "parked_at": None,
            "park_reason": row["reason"],
            "ended_at": None,
            "started_at": row["queued_at"],
        }
        for row in rows
        if row["child_name"] not in live_names
    ]


def _waiting(conn: sqlite3.Connection, run: sqlite3.Row) -> dict:
    run_id = run["run_id"]
    questions = [
        {
            "directive_id": row["directive_id"],
            "question": row["question"] or row["resolution"] or row["body"],
            "asked_at": row["created_at"],
        }
        for row in conn.execute(
            "SELECT directive_id, question, resolution, body, created_at FROM directives "
            "WHERE run_id = ? AND state = 'open' AND outcome = 'needs_user' "
            "ORDER BY directive_id",
            (run_id,),
        )
    ]
    marks = ", ".join("?" for _ in ATTENTION_FINDINGS)
    findings = [
        {
            "finding_id": row["finding_id"],
            "kind": row["kind"],
            "agent": row["name"],
            "detail": row["detail"],
            "since": row["first_seen_at"],
        }
        for row in conn.execute(
            "SELECT f.finding_id, f.kind, f.detail, f.first_seen_at, a.name FROM "
            "watchdog_findings f LEFT JOIN agents a ON a.agent_id = f.agent_id "
            f"WHERE f.run_id = ? AND f.cleared_at IS NULL AND f.kind IN ({marks}) "
            "ORDER BY f.finding_id",
            (run_id, *ATTENTION_FINDINGS),
        )
    ]
    paused = None
    if run["state"] == "paused":
        row = conn.execute(
            "SELECT e.reason FROM agent_events e JOIN agents a ON a.agent_id = e.agent_id "
            "WHERE a.run_id = ? AND e.to_state = 'paused' ORDER BY e.event_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        paused = (row["reason"] if row is not None else None) or "no reason recorded"
    held = (
        permission.open_requests(conn, run_id, utcnow())
        if _has_table(conn, "permission_requests")
        else []
    )
    permissions = [
        {
            "request_id": row["request_id"],
            "agent": row["name"],
            "tool": row["tool"],
            "summary": row["summary"],
            "reason": row["reason"],
            "asked_at": row["created_at"],
            "expires_at": row["expires_at"],
        }
        for row in held
    ]
    return {
        "questions": questions,
        "findings": findings,
        "paused": paused,
        "permissions": permissions,
    }


def document(
    repo_root: Path,
    run_id: int | None = None,
    sessions_dir: Path | None = None,
    waiting: frozenset[str] = frozenset(),
    detail: str | None = None,
    brief: str | None = None,
    todos: bool = False,
    messages: bool = False,
) -> dict:
    path = ledger_path(repo_root)
    base = {"repo": str(repo_root), "generated_at": stamp(utcnow())}
    if not path.is_file():
        return {**base, "runs": [], "error": "no ledger"}
    sessions = live_sessions(sessions_dir)
    error = "the ledger did not open"
    for opener in (open_readonly, _open_plain):
        try:
            conn = opener(path)
        except sqlite3.Error as exc:
            error = str(exc)
            continue
        try:
            return {
                **base,
                **snapshot(conn, sessions, run_id, waiting, detail, brief, todos, messages),
            }
        except sqlite3.Error as exc:
            error = str(exc)
        finally:
            conn.close()
    return {**base, "runs": [], "error": error}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    # The panel opens the ledger read-only and never runs migrate, so a ledger no server has
    # opened since a table was added to schema.sql still lacks that table.
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _open_plain(path: Path) -> sqlite3.Connection:
    # A read-only open fails while the server holds the WAL and its shared-memory file is not
    # readable; a plain open still only runs SELECTs here.
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ledger.py panel")
    parser.add_argument("--repo", type=Path, default=None, help="host repo root; default: cwd")
    parser.add_argument("--run", type=int, default=None, help="run id; default: every run")
    parser.add_argument(
        "--waiting",
        action="append",
        default=[],
        help="a session id or name the listing shows waiting; its agent carries its request",
    )
    parser.add_argument("--detail", default=None, help="an agent id whose recent steps to read")
    parser.add_argument(
        "--brief",
        default=None,
        help="a task id (such as file_id:12) whose brief to carry; the others carry has_brief only",
    )
    parser.add_argument(
        "--todos",
        action="store_true",
        help="carry each agent's Claude task list; else todos is null",
    )
    parser.add_argument(
        "--messages",
        action="store_true",
        help="carry each run's messages and directives; else messages is null",
    )
    args = parser.parse_args(argv)
    doc = document(
        (args.repo or Path.cwd()).resolve(),
        args.run,
        waiting=frozenset(args.waiting),
        detail=args.detail,
        brief=args.brief,
        todos=args.todos,
        messages=args.messages,
    )
    sys.stdout.write(json.dumps(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
