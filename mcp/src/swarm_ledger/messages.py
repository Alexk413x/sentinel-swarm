from __future__ import annotations

import json
import secrets
import sqlite3

from . import notify, pauses
from .agreements import test_run_passed
from .clock import utcnow
from .db import NOW, dict_rows, in_clause, row_dict, write_tx
from .drafts import draft_applied
from .host import LedgerHost
from .identity import Caller, LedgerError, require_role, require_run, resolve
from .queries import (
    DIRECTIVES_RESOLVED_SHOWN,
    USER_DIRECTIVE_SOURCES,
    latest_live_oracle,
    recent_directives,
    unread_count,
)

_DIRECTIVE_SOURCES = ("user_chat", "outside_session", "skill", "watchdog", "driver")
_DIRECTIVE_OUTCOMES = ("applied", "scheduled", "declined", "needs_user")
DIRECTIVE_WAKE_REASON = "user_directive"
DIRECTIVE_WAKE_POINTER = "The user sent a directive. Call directive_inbox() and act on it."
MESSAGE_BODY_MAX = 2_000
INBOX_BODY_BUDGET = 40_000
INBOX_CLAIM_SECONDS = 120
MESSAGE_TYPES = ("blocked", "question", "done", "change")
_MESSAGE_COLUMNS = (
    "message_id, run_id, from_name, to_name, type, records_json, body, read_at, created_at"
)
_RECORD_FORMS = "run:<id>, handoff:<id>, issue:<id>, draft:<id>, file:<id> or file:<path>"
_RECORD_QUERIES = {
    "run": "SELECT test_run_id FROM test_runs WHERE test_run_id = ? AND run_id = ?",
    "handoff": (
        "SELECT h.handoff_id FROM handoffs h JOIN files f ON f.file_id = h.file_id "
        "JOIN modules m ON m.module_id = f.module_id "
        "JOIN phases p ON p.phase_id = m.phase_id WHERE h.handoff_id = ? AND p.run_id = ?"
    ),
    "issue": "SELECT issue_id FROM issues WHERE issue_id = ? AND run_id = ?",
    "draft": "SELECT draft_id FROM drafts WHERE draft_id = ? AND run_id = ?",
    "file": (
        "SELECT f.file_id FROM files f JOIN modules m ON m.module_id = f.module_id "
        "JOIN phases p ON p.phase_id = m.phase_id WHERE f.file_id = ? AND p.run_id = ?"
    ),
}
_UNCLAIMED = (
    f"(claim_id IS NULL OR claimed_at < strftime('%Y-%m-%dT%H:%M:%fZ','now',"
    f"'-{INBOX_CLAIM_SECONDS} seconds'))"
)


class MessagesMixin(LedgerHost):
    def message_post(
        self,
        caller: str,
        agent_id: str,
        to_name: str,
        body: str,
        # The tool requires it. The default serves a running server whose front still lists
        # the tool without it while a new worker process loads this module.
        type: str = "change",
        records: list[str] | None = None,
    ) -> dict:
        if type not in MESSAGE_TYPES:
            raise LedgerError(
                f"unknown message type {type!r}; use one of {', '.join(MESSAGE_TYPES)}"
            )
        if type == "done" and not records:
            raise LedgerError(
                f"a done message needs at least one record that shows the result: {_RECORD_FORMS}"
            )
        if len(body) > MESSAGE_BODY_MAX:
            raise LedgerError(
                f"the body has {len(body)} characters; a message takes at most "
                f"{MESSAGE_BODY_MAX}. Store the detail in its ledger record and point at it"
            )
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            names = {
                row["name"]
                for row in conn.execute("SELECT name FROM agents WHERE run_id = ?", (c.run_id,))
            }
            if to_name not in names:
                raise LedgerError(
                    f"no agent named {to_name!r} in this run; registered names: {sorted(names)}"
                )
            allowed = {row["name"] for row in self.message_peers(conn, c)}
            if to_name not in allowed:
                raise LedgerError(
                    f"{c.name!r} posts only to its parent, its children, and its siblings: "
                    f"{sorted(allowed)}. Reach {to_name!r} through that chain; a change to a "
                    "file goes through cr_open"
                )
            named = sorted({self._record_id(conn, c.run_id, r) for r in records or []})
            records_json = json.dumps(named) if named else None
            unread = conn.execute(
                "SELECT message_id FROM messages WHERE run_id = ? AND from_name = ? "
                "AND to_name = ? AND type = ? AND read_at IS NULL AND records_json IS ? "
                "AND (records_json IS NOT NULL OR body = ?)",
                (c.run_id, c.name, to_name, type, records_json, body),
            ).fetchone()
            if unread is not None:
                raise LedgerError(
                    f"message {unread['message_id']}, your {type!r} message to {to_name} about "
                    "the same records, is still unread; do not send it again"
                )
            cur = conn.execute(
                "INSERT INTO messages (run_id, from_name, to_name, body, type, records_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (c.run_id, c.name, to_name, body, type, records_json),
            )
            message_id = cur.lastrowid
            recipient = conn.execute(
                "SELECT agent_id FROM agents WHERE run_id = ? AND name = ? AND ended_at IS NULL",
                (c.run_id, to_name),
            ).fetchone()
            wakeup = self._owe_wakeup(
                conn,
                c,
                recipient["agent_id"] if recipient is not None else None,
                "message_post",
                f"Message {message_id} from {c.name} is waiting in the ledger; "
                "read it with message_inbox.",
                holdable=type == "done",
            )

        message = row_dict(self.conn, "messages", "message_id", message_id)
        message["records"] = json.loads(message.pop("records_json") or "[]")
        message["next"] = self.next_step(wakeup)
        return message

    def message_peers(self, conn: sqlite3.Connection, c: Caller) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND agent_id != ? AND (agent_id = ? "
            "OR parent_agent_id = ? OR (? IS NOT NULL AND parent_agent_id = ?))",
            (
                c.run_id,
                c.agent_id,
                c.parent_agent_id,
                c.agent_id,
                c.parent_agent_id,
                c.parent_agent_id,
            ),
        ).fetchall()

    @staticmethod
    def _inbox_batch(
        conn: sqlite3.Connection, run_id: int | None, name: str
    ) -> tuple[list[int], int]:
        rows = conn.execute(
            "SELECT message_id, LENGTH(body) AS size FROM messages "
            f"WHERE run_id = ? AND to_name = ? AND read_at IS NULL AND {_UNCLAIMED} "
            "ORDER BY message_id",
            (run_id, name),
        ).fetchall()
        ids: list[int] = []
        used = 0
        for row in rows:
            # The first message always goes out, so one that the ledger wrote over the
            # budget cannot block the inbox.
            if ids and used + row["size"] > INBOX_BODY_BUDGET:
                break
            ids.append(row["message_id"])
            used += row["size"]
        return ids, len(rows) - len(ids)

    @staticmethod
    def _record_id(conn: sqlite3.Connection, run_id: int | None, record: str) -> str:
        kind, _, key = record.strip().partition(":")
        query = _RECORD_QUERIES.get(kind)
        if query is None or not key:
            raise LedgerError(f"unknown record {record!r}; name one as {_RECORD_FORMS}")
        if kind == "file" and not key.isdigit():
            row = conn.execute(
                "SELECT f.file_id FROM files f JOIN modules m ON m.module_id = f.module_id "
                "JOIN phases p ON p.phase_id = m.phase_id WHERE f.path = ? AND p.run_id = ? "
                "ORDER BY f.file_id DESC LIMIT 1",
                (key, run_id),
            ).fetchone()
        else:
            row = conn.execute(query, (int(key), run_id)).fetchone() if key.isdigit() else None
        if row is None:
            raise LedgerError(f"no record {record!r} in this run; name one as {_RECORD_FORMS}")
        return f"{kind}:{row[0]}"

    def _run_facts(self, conn: sqlite3.Connection, test_run_id: int) -> dict:
        row = conn.execute(
            "SELECT * FROM test_runs WHERE test_run_id = ?", (test_run_id,)
        ).fetchone()
        facts = {"scope": row["scope"], "target": row["target"]}
        if row["state"] != "done":
            return facts | {"state": row["state"]}
        counts = {key: row[key] for key in ("passed", "failed", "skipped", "errors")}
        return facts | {"ok": test_run_passed(row)} | counts

    def _record_facts(self, conn: sqlite3.Connection, reader: Caller, record: str) -> dict:
        kind, _, key = record.partition(":")
        number = int(key)
        if kind == "run":
            return {"record": record} | self._run_facts(conn, number)
        if kind == "draft":
            draft = row_dict(conn, "drafts", "draft_id", number)
            return {
                "record": record,
                "path": draft["path"],
                "lines": draft["lines"],
                "applied": draft_applied(self.repo_root, draft),
            }
        if kind == "handoff":
            row = conn.execute(
                "SELECT h.state, h.test_run_id, f.path FROM handoffs h "
                "JOIN files f ON f.file_id = h.file_id WHERE h.handoff_id = ?",
                (number,),
            ).fetchone()
            facts = {"record": record, "path": row["path"], "state": row["state"]}
            if row["test_run_id"] is not None:
                facts["run"] = self._run_facts(conn, row["test_run_id"])
            return facts
        if kind == "issue":
            issue = row_dict(conn, "issues", "issue_id", number)
            if reader.role in ("lead", "coder") and self._hidden_from_lead(reader, issue):
                return {"record": record, "hidden": "score the handoff first"}
            return {"record": record} | {
                key: issue[key] for key in ("title", "state", "round", "attempts")
            }
        row = conn.execute(
            "SELECT f.path, f.state, a.name AS owner_name, f.owner_agent_id FROM files f "
            "LEFT JOIN agents a ON a.agent_id = f.owner_agent_id WHERE f.file_id = ?",
            (number,),
        ).fetchone()
        return {
            "record": record,
            "path": row["path"],
            "state": row["state"],
            "owner": row["owner_name"] or row["owner_agent_id"],
        }

    def _messages(self, conn: sqlite3.Connection, reader: Caller, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        messages = dict_rows(
            conn.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE message_id IN ({in_clause(ids)}) "
                "ORDER BY message_id",
                ids,
            )
        )
        for message in messages:
            records = json.loads(message.pop("records_json") or "[]")
            if records:
                message["records"] = [self._record_facts(conn, reader, r) for r in records]
            if message["type"] is None:
                del message["type"]
        return messages

    def _settle_read_wakeups(self, conn: sqlite3.Connection, c: Caller) -> list[str]:
        if unread_count(conn, c.run_id or 0, c.name):
            return []
        where = "to_agent_id = ? AND sent_at IS NULL AND hold > 0 AND reason = 'message_post'"
        senders = [
            row["from_agent_id"]
            for row in conn.execute(
                f"SELECT DISTINCT from_agent_id FROM wakeups WHERE {where}", (c.agent_id,)
            )
        ]
        conn.execute(f"UPDATE wakeups SET sent_at = {NOW} WHERE {where}", (c.agent_id,))
        return senders

    def message_inbox(self, caller: str, agent_id: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            ids, remaining = self._inbox_batch(conn, c.run_id, c.name)
            if ids:
                conn.execute(
                    f"UPDATE messages SET read_at = {NOW} WHERE message_id IN ({in_clause(ids)})",
                    ids,
                )
            messages = self._messages(conn, c, ids)
            senders = self._settle_read_wakeups(conn, c)

        for sender in senders:
            self.release_closed_driver(sender)
        return {"messages": messages, "remaining": remaining}

    def inbox_take(self, c: Caller) -> dict:
        with write_tx(self.conn) as conn:
            ids, remaining = self._inbox_batch(conn, c.run_id, c.name)
            if not ids:
                return {"claim": None, "messages": [], "remaining": remaining}
            claim = secrets.token_hex(8)
            conn.execute(
                f"UPDATE messages SET claim_id = ?, claimed_at = {NOW} "
                f"WHERE message_id IN ({in_clause(ids)})",
                (claim, *ids),
            )
            messages = self._messages(conn, c, ids)
        for message in messages:
            del message["read_at"]
        return {"claim": claim, "messages": messages, "remaining": remaining}

    def inbox_settle(self, c: Caller, claim: str, *, read: bool) -> int:
        with write_tx(self.conn) as conn:
            change = f"read_at = {NOW}" if read else "claim_id = NULL, claimed_at = NULL"
            cur = conn.execute(
                f"UPDATE messages SET {change} WHERE claim_id = ? AND run_id = ? "
                "AND to_name = ? AND read_at IS NULL",
                (claim, c.run_id, c.name),
            )
            senders = self._settle_read_wakeups(conn, c) if read else []
        for sender in senders:
            self.release_closed_driver(sender)
        return cur.rowcount

    def directive_submit(
        self, source: str, sender_name: str | None, body: str, reply_to: int | None = None
    ) -> dict:
        if source not in _DIRECTIVE_SOURCES:
            raise LedgerError(
                f"unknown directive source {source!r}; use one of {sorted(_DIRECTIVE_SOURCES)}. "
                "An agent that needs the Oracle uses message_post"
            )
        with write_tx(self.conn) as conn:
            run = self._active_run(conn)
            if reply_to is not None:
                parent = conn.execute(
                    "SELECT 1 FROM directives WHERE directive_id = ? AND run_id = ?",
                    (reply_to, run["run_id"]),
                ).fetchone()
                if parent is None:
                    raise LedgerError(f"reply_to {reply_to!r} names no directive of this run")
                # Resolves any open directive it answers, not only a needs_user one: the
                # outcome column is left as-is, so a needs_user question stays on the row.
                conn.execute(
                    f"UPDATE directives SET state = 'resolved', resolved_at = {NOW} "
                    "WHERE directive_id = ? AND state = 'open'",
                    (reply_to,),
                )
            cur = conn.execute(
                "INSERT INTO directives (run_id, source, sender_name, body, reply_to) "
                "VALUES (?, ?, ?, ?, ?)",
                (run["run_id"], source, sender_name, body, reply_to),
            )
            directive_id = cur.lastrowid
            oracle = latest_live_oracle(conn, run["run_id"])
            if oracle is not None and source in USER_DIRECTIVE_SOURCES:
                # An idle Oracle reads no inbox; its own mod delivers this from the self-wake poll.
                pauses.owe_oracle_wakeup(
                    conn,
                    run["run_id"],
                    oracle["agent_id"],
                    DIRECTIVE_WAKE_REASON,
                    DIRECTIVE_WAKE_POINTER,
                    utcnow(),
                )

        return row_dict(self.conn, "directives", "directive_id", directive_id)

    def directive_inbox(self, caller: str, agent_id: str) -> list[dict]:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            conn.execute(
                f"UPDATE directives SET notified_at = {NOW} WHERE run_id = ? "
                "AND state = 'open' AND notified_at IS NULL",
                (c.run_id,),
            )
            conn.execute(
                f"UPDATE directives SET seen_at = {NOW} WHERE run_id = ? "
                "AND state = 'open' AND seen_at IS NULL",
                (c.run_id,),
            )
            self._settle_directive_wakeups(conn, c.run_id)
            return dict_rows(
                conn.execute(
                    "SELECT * FROM directives WHERE run_id = ? AND state = 'open' "
                    "ORDER BY directive_id",
                    (c.run_id,),
                )
            )

    def directive_ack(self, caller: str, agent_id: str, directive_id: int, note: str) -> dict:
        if not note.strip():
            raise LedgerError(
                "directive_ack needs a note that says when or how the directive applies"
            )
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            row = conn.execute(
                "SELECT state FROM directives WHERE directive_id = ? AND run_id = ?",
                (directive_id, c.run_id),
            ).fetchone()
            if row is None:
                raise LedgerError(f"unknown directive_id {directive_id!r}")
            if row["state"] != "open":
                raise LedgerError(
                    f"directive {directive_id} is already resolved; directive_ack takes an open one"
                )
            conn.execute(
                f"UPDATE directives SET queued_at = {NOW}, queue_note = ?, "
                f"seen_at = COALESCE(seen_at, {NOW}) WHERE directive_id = ?",
                (note, directive_id),
            )
            self._settle_directive_wakeups(conn, c.run_id)
        return row_dict(self.conn, "directives", "directive_id", directive_id)

    def directive_status(self, limit: int = DIRECTIVES_RESOLVED_SHOWN) -> list[dict]:
        with write_tx(self.conn) as conn:
            run = self._active_run(conn)
            return recent_directives(conn, run["run_id"], limit)

    def watch_armed(self, timeout_ms: int | None) -> dict:
        expires = (
            f"strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '+{timeout_ms / 1000:.3f} seconds')"
            if timeout_ms is not None and timeout_ms > 0
            else "NULL"
        )
        with write_tx(self.conn) as conn:
            run = self._active_run(conn)
            conn.execute(
                f"UPDATE runs SET watch_heartbeat_at = {NOW}, watch_expires_at = {expires} "
                "WHERE run_id = ?",
                (run["run_id"],),
            )
        return row_dict(self.conn, "runs", "run_id", run["run_id"])

    def directive_resolve(
        self, caller: str, agent_id: str, directive_id: int, outcome: str, resolution: str
    ) -> dict:
        if outcome not in _DIRECTIVE_OUTCOMES:
            raise LedgerError(
                f"unknown directive outcome {outcome!r}; use one of {list(_DIRECTIVE_OUTCOMES)}"
            )
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            if (
                conn.execute(
                    "SELECT 1 FROM directives WHERE directive_id = ?", (directive_id,)
                ).fetchone()
                is None
            ):
                raise LedgerError(f"unknown directive_id {directive_id!r}")
            if outcome == "needs_user":
                conn.execute(
                    "UPDATE directives SET state = 'open', outcome = ?, resolution = ?, "
                    "resolved_at = NULL, question = ? WHERE directive_id = ?",
                    (outcome, resolution, resolution, directive_id),
                )
                self._record_needs_user(conn, c.run_id, directive_id, resolution)
            else:
                conn.execute(
                    f"UPDATE directives SET state = 'resolved', outcome = ?, resolution = ?, "
                    f"resolved_at = {NOW} WHERE directive_id = ?",
                    (outcome, resolution, directive_id),
                )
            self._settle_directive_wakeups(conn, c.run_id)

        return row_dict(self.conn, "directives", "directive_id", directive_id)

    def _settle_directive_wakeups(self, conn: sqlite3.Connection, run_id: int | None) -> None:
        marks = ", ".join("?" for _ in USER_DIRECTIVE_SOURCES)
        conn.execute(
            f"UPDATE wakeups SET sent_at = {NOW} WHERE run_id = ? AND reason = ? "
            "AND sent_at IS NULL AND NOT EXISTS (SELECT 1 FROM directives WHERE run_id = ? "
            f"AND state = 'open' AND seen_at IS NULL AND outcome IS NULL AND source IN ({marks}))",
            (run_id, DIRECTIVE_WAKE_REASON, run_id, *USER_DIRECTIVE_SOURCES),
        )

    def user_ask(self, caller: str, agent_id: str, question: str) -> dict:
        if not question.strip():
            raise LedgerError("user_ask needs the question for the user")
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            run_id = require_run(c, "oracle")
            cur = conn.execute(
                "INSERT INTO directives (run_id, source, sender_name, body, outcome, resolution, "
                "question) VALUES (?, 'oracle', ?, ?, 'needs_user', ?, ?)",
                (run_id, c.name, question, question, question),
            )
            directive_id = int(cur.lastrowid or 0)
            self._record_needs_user(conn, run_id, directive_id, question)

        return row_dict(self.conn, "directives", "directive_id", directive_id) | {
            "next": (
                "The user is notified. Keep every part of the run that does not need the answer "
                "moving. The answer comes back in directive_inbox() as a reply to this directive."
            )
        }

    def _record_needs_user(
        self, conn: sqlite3.Connection, run_id: int | None, directive_id: int, question: str
    ) -> None:
        if run_id is None:
            return
        notify.record(
            conn,
            run_id,
            kind="warning",
            event_key=f"needs_user:{directive_id}",
            message=f"The swarm needs you (directive {directive_id}): {question}",
            channels=self.settings.channels_for("needs_user"),
        )
