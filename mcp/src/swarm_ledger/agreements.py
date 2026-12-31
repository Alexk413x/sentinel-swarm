from __future__ import annotations

import json
import re
import sqlite3
from typing import Literal

from . import settle
from .db import NOW, dict_rows, in_clause, row_dict, write_tx
from .host import LedgerHost
from .identity import ROLE_RANK, Caller, LedgerError, caller_of, parent_chain, require_role, resolve
from .waits import latest_file

_CR_BLOCKING_STATES = ("open", "accepted", "completed")
_PENDING_STATES = ("open", "lead_agreed", "manager_agreed")
_UNSETTLED_STATES = (*_PENDING_STATES, "pushed_back")
_FIRST_LEVEL = {"coder": "lead", "lead": "manager", "manager": "oracle"}
_AGREED_STATE = {"lead": "lead_agreed", "manager": "manager_agreed", "oracle": "signed_off"}
_NEXT_LEVEL = {"lead": "manager", "manager": "oracle", "oracle": None}
_ROLE_TITLE = {"lead": "Lead", "manager": "Manager", "oracle": "Oracle"}


def test_run_passed(row: sqlite3.Row) -> bool:
    return (
        row["state"] == "done"
        and row["exit_code"] == 0
        and (row["failed"] or 0) == 0
        and (row["errors"] or 0) == 0
        and (row["skipped"] or 0) == (row["allowed_skipped"] or 0)
        and (row["passed"] or 0) >= 1
        and (row["build_command"] is None or row["build_exit_code"] == 0)
    )


def work_scope(
    conn: sqlite3.Connection, file_id: int | None, agent_id: str | None
) -> tuple[int | None, int | None]:
    if file_id is not None:
        scope = conn.execute(
            "SELECT m.module_id, m.phase_id FROM files f "
            "JOIN modules m ON m.module_id = f.module_id WHERE f.file_id = ?",
            (file_id,),
        ).fetchone()
        if scope is not None:
            return scope["module_id"], scope["phase_id"]
    agent = conn.execute(
        "SELECT module_id, phase_id FROM agents WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    if agent is None:
        return None, None
    return agent["module_id"], agent["phase_id"]


class AgreementsMixin(LedgerHost):
    # -- Shared helpers -----------------------------------------------------

    def nearest_live_agent(self, conn: sqlite3.Connection, agent_id: str | None) -> dict | None:
        return next(
            (dict(row) for row in parent_chain(conn, agent_id) if row["ended_at"] is None), None
        )

    def _cr_recipient(
        self, conn: sqlite3.Connection, c: Caller, file_row: sqlite3.Row
    ) -> sqlite3.Row:
        owner_name = file_row["owner_agent_id"]
        if owner_name:
            owner = conn.execute(
                "SELECT * FROM agents WHERE run_id = ? AND name = ? AND ended_at IS NULL "
                "ORDER BY started_at DESC LIMIT 1",
                (c.run_id, owner_name),
            ).fetchone()
            if owner is not None:
                return owner
        lead = conn.execute(
            "SELECT * FROM agents WHERE module_id = ? AND role = 'lead' AND ended_at IS NULL "
            "ORDER BY started_at DESC LIMIT 1",
            (file_row["module_id"],),
        ).fetchone()
        if lead is not None:
            return lead
        module_row = conn.execute(
            "SELECT phase_id FROM modules WHERE module_id = ?", (file_row["module_id"],)
        ).fetchone()
        phase_id = module_row["phase_id"] if module_row is not None else None
        if phase_id is not None:
            manager = conn.execute(
                "SELECT * FROM agents WHERE phase_id = ? AND role = 'manager' AND ended_at IS NULL "
                "ORDER BY started_at DESC LIMIT 1",
                (phase_id,),
            ).fetchone()
            if manager is not None:
                return manager
        oracle = conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND role = 'oracle' AND ended_at IS NULL "
            "ORDER BY started_at DESC LIMIT 1",
            (c.run_id,),
        ).fetchone()
        if oracle is None:
            raise LedgerError("no live Oracle for this run")
        return oracle

    # -- Gates called from review.py and ledger.py ---------------------------

    def _block_handoff_for_open_cr(self, conn: sqlite3.Connection, file_id: int) -> None:
        # A file with no test_path has no test run to close its change request; its next
        # handoff is the evidence, so that handoff must not wait on the request.
        rows = conn.execute(
            "SELECT cr.cr_id FROM change_requests cr JOIN agents a ON a.agent_id = cr.to_agent_id "
            "JOIN files f ON f.file_id = cr.file_id "
            "WHERE cr.file_id = ? AND cr.state = 'accepted' AND a.role = 'coder' "
            "AND f.test_path IS NOT NULL",
            (file_id,),
        ).fetchall()
        if rows:
            ids = [r["cr_id"] for r in rows]
            raise LedgerError(
                f"change request(s) {ids} are accepted and not completed on this file; "
                "call cr_complete first"
            )

    def _reassign_crs_of(self, conn: sqlite3.Connection, agent: sqlite3.Row) -> None:
        rows = conn.execute(
            "SELECT cr_id, path, state FROM change_requests WHERE to_agent_id = ? "
            "AND state IN ('open', 'accepted') ORDER BY cr_id",
            (agent["agent_id"],),
        ).fetchall()
        heir = self.nearest_live_agent(conn, agent["agent_id"]) if rows else None
        if heir is None:
            return
        for row in rows:
            conn.execute(
                "UPDATE change_requests SET to_agent_id = ? WHERE cr_id = ?",
                (heir["agent_id"], row["cr_id"]),
            )
            next_call = "cr_accept" if row["state"] == "open" else "cr_complete"
            conn.execute(
                "INSERT INTO messages (run_id, from_name, to_name, body) VALUES (?, ?, ?, ?)",
                (
                    agent["run_id"],
                    agent["name"],
                    heir["name"],
                    f"{agent['name']} was released while change request {row['cr_id']} for "
                    f"{row['path']} was {row['state']}. It is yours now: call {next_call} "
                    "when the work is done.",
                ),
            )

    def _block_phase_hand_up_for_cr(self, conn: sqlite3.Connection, phase_id: int) -> None:
        rows = conn.execute(
            "SELECT cr.cr_id, a.name FROM change_requests cr "
            "JOIN files f ON f.file_id = cr.file_id "
            "JOIN modules m ON m.module_id = f.module_id "
            "LEFT JOIN agents a ON a.agent_id = cr.to_agent_id "
            "WHERE m.phase_id = ? AND cr.state = 'accepted' ORDER BY cr.cr_id",
            (phase_id,),
        ).fetchall()
        if rows:
            waits = ", ".join(f"{r['cr_id']} (recipient {r['name']})" for r in rows)
            raise LedgerError(
                f"change request(s) in the phase are accepted and not completed: {waits}. "
                "Each recipient calls cr_complete before the phase hands up"
            )

    def _block_approve_for_cr(self, conn: sqlite3.Connection, file_id: int) -> None:
        rows = conn.execute(
            "SELECT cr_id FROM change_requests WHERE file_id = ? "
            f"AND state IN ({in_clause(_CR_BLOCKING_STATES)})",
            (file_id, *_CR_BLOCKING_STATES),
        ).fetchall()
        if rows:
            ids = [r["cr_id"] for r in rows]
            raise LedgerError(f"change request(s) {ids} on this file are not verified")

    def _block_approve_for_departures(self, conn: sqlite3.Connection, handoff_id: int) -> None:
        self._block_return_for_open_departures(conn, handoff_id)
        pushed_rows = conn.execute(
            "SELECT departure_id FROM departures WHERE handoff_id = ? AND state = 'pushed_back'",
            (handoff_id,),
        ).fetchall()
        if pushed_rows:
            ids = [r["departure_id"] for r in pushed_rows]
            raise LedgerError(
                f"departure(s) {ids} are pushed back; a pushed-back departure is a return: "
                "call return_work"
            )

    def _block_return_for_open_departures(self, conn: sqlite3.Connection, handoff_id: int) -> None:
        open_rows = conn.execute(
            "SELECT departure_id FROM departures WHERE handoff_id = ? AND state = 'open' "
            "AND level = 'lead'",
            (handoff_id,),
        ).fetchall()
        if open_rows:
            ids = [r["departure_id"] for r in open_rows]
            raise LedgerError(f"departure(s) {ids} are open; decide each with departure_decide")

    def _mark_departures_reworked(
        self, conn: sqlite3.Connection, file_id: int, handoff_id: int
    ) -> None:
        conn.execute(
            f"UPDATE departures SET state = 'reworked', reworked_at = {NOW}, "
            "reworked_by_handoff_id = ? WHERE file_id = ? AND kind = 'departure' "
            "AND state = 'pushed_back'",
            (handoff_id, file_id),
        )

    def _block_module_review_for_departures(self, conn: sqlite3.Connection, module_id: int) -> None:
        rows = [
            row
            for row in self._blocking_departures(conn, _UNSETTLED_STATES, module_id=module_id)
            if row["state"] == "pushed_back" or row["level"] in ("lead", "manager")
        ]
        if rows:
            raise LedgerError(
                f"departure(s) {[r['departure_id'] for r in rows]} in the module are not decided "
                f"by the Manager yet: {self._describe_waits(conn, rows)}"
            )

    def _block_phase_review_for_departures(self, conn: sqlite3.Connection, phase_id: int) -> None:
        rows = self._blocking_departures(conn, _UNSETTLED_STATES, phase_id=phase_id)
        if rows:
            raise LedgerError(
                f"departure(s) {[r['departure_id'] for r in rows]} in the phase are not signed "
                f"off by the Oracle or reworked: {self._describe_waits(conn, rows)}"
            )

    def _block_run_finish_for_departures(self, conn: sqlite3.Connection, run_id: int) -> None:
        rows = self._blocking_departures(conn, _UNSETTLED_STATES, run_id=run_id)
        if rows:
            raise LedgerError(
                f"departure(s) {[r['departure_id'] for r in rows]} are not signed off or "
                f"reworked: {self._describe_waits(conn, rows)}"
            )

    def _block_phase_approval_for_cr(self, conn: sqlite3.Connection, phase_id: int) -> None:
        rows = conn.execute(
            "SELECT cr.cr_id FROM change_requests cr JOIN files f ON f.file_id = cr.file_id "
            "JOIN modules m ON m.module_id = f.module_id "
            f"WHERE m.phase_id = ? AND cr.state IN ({in_clause(_CR_BLOCKING_STATES)})",
            (phase_id, *_CR_BLOCKING_STATES),
        ).fetchall()
        if rows:
            ids = [r["cr_id"] for r in rows]
            raise LedgerError(f"change request(s) {ids} in the phase are not verified")

    def _block_run_finish_for_cr(self, conn: sqlite3.Connection, run_id: int) -> None:
        rows = conn.execute(
            "SELECT cr_id FROM change_requests WHERE run_id = ? "
            f"AND state IN ({in_clause(_CR_BLOCKING_STATES)})",
            (run_id, *_CR_BLOCKING_STATES),
        ).fetchall()
        if rows:
            ids = [r["cr_id"] for r in rows]
            raise LedgerError(f"change request(s) {ids} are not verified")

    # -- Change requests ------------------------------------------------------

    def cr_open(self, caller: str, agent_id: str, path: str, body: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            file_row = latest_file(conn, c.run_id, path)
            if file_row is None:
                raise LedgerError(f"no module plans {path!r}; ask your parent to plan it")
            recipient = self._cr_recipient(conn, c, file_row)
            if recipient["agent_id"] == c.agent_id:
                raise LedgerError(f"{caller!r} already owns {path!r}; edit it directly")

            cur = conn.execute(
                "INSERT INTO change_requests (run_id, from_agent_id, to_agent_id, file_id, "
                "path, state, body) VALUES (?, ?, ?, ?, ?, 'open', ?)",
                (c.run_id, c.agent_id, recipient["agent_id"], file_row["file_id"], path, body),
            )
            cr_id = cur.lastrowid
            wakeup = self._owe_wakeup(
                conn,
                c,
                recipient["agent_id"],
                "cr_open",
                f"Change request {cr_id} for {path} is waiting in the ledger; "
                "read it with cr_list.",
            )

        row = row_dict(self.conn, "change_requests", "cr_id", cr_id)
        row["next"] = self.next_step(wakeup)
        return row

    def cr_accept(self, caller: str, agent_id: str, cr_id: int, accept: bool, reason: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            row = conn.execute("SELECT * FROM change_requests WHERE cr_id = ?", (cr_id,)).fetchone()
            if row is None:
                raise LedgerError(f"unknown cr_id {cr_id!r}")
            if row["to_agent_id"] != c.agent_id:
                raise LedgerError(f"{caller!r} is not the recipient of change request {cr_id}")
            if row["state"] != "open":
                raise LedgerError(f"change request {cr_id} is {row['state']}, not open")
            if not accept and not reason.strip():
                raise LedgerError("a decline needs a non-empty reason")

            new_state = "accepted" if accept else "declined"
            if accept:
                conn.execute(
                    f"UPDATE change_requests SET state = ?, decision_reason = ?, "
                    f"accepted_at = {NOW}, decided_at = {NOW}, accepted_test_run_id = "
                    "(SELECT COALESCE(MAX(test_run_id), 0) FROM test_runs) WHERE cr_id = ?",
                    (new_state, reason, cr_id),
                )
            else:
                conn.execute(
                    f"UPDATE change_requests SET state = ?, decision_reason = ?, "
                    f"decided_at = {NOW} WHERE cr_id = ?",
                    (new_state, reason, cr_id),
                )
            wakeup = self._owe_wakeup(
                conn,
                c,
                row["from_agent_id"],
                "cr_accept",
                f"Change request {cr_id} for {row['path']} was {new_state}; read it with cr_list.",
            )

        result = row_dict(self.conn, "change_requests", "cr_id", cr_id)
        result["next"] = self.next_step(wakeup)
        return result

    def _carry_crs_to_file(
        self, conn: sqlite3.Connection, run_id: int | None, path: str, file_id: int | None
    ) -> None:
        conn.execute(
            "UPDATE change_requests SET file_id = ? WHERE run_id = ? "
            f"AND state IN ({in_clause(_CR_BLOCKING_STATES)}) "
            "AND file_id IN (SELECT file_id FROM files WHERE path = ? AND file_id != ? "
            "AND state = 'superseded')",
            (file_id, run_id, *_CR_BLOCKING_STATES, path, file_id),
        )

    def _cr_files(self, conn: sqlite3.Connection, cr_row: sqlite3.Row) -> list[sqlite3.Row]:
        # The CR's file and every later file on its path in the run: a re-claim supersedes the
        # file a request names, and the work lands on the file that replaced it.
        return conn.execute(
            "SELECT f.* FROM files f JOIN modules m ON m.module_id = f.module_id "
            "JOIN phases p ON p.phase_id = m.phase_id "
            "WHERE p.run_id = ? AND f.path = ? AND f.file_id >= ? ORDER BY f.file_id",
            (cr_row["run_id"], cr_row["path"], cr_row["file_id"]),
        ).fetchall()

    def _cr_targets(self, files: list[sqlite3.Row], cr_row: sqlite3.Row) -> tuple[str, ...]:
        # A Coder's evidence is normally the run of its own test file, whose target is the
        # test_path, not the CR's source path; accept either.
        targets = {cr_row["path"]}
        targets.update(f["test_path"] for f in files if f["test_path"])
        return tuple(targets)

    def _cr_evidence(
        self, conn: sqlite3.Connection, cr_row: sqlite3.Row, recipient_role: str, c: Caller
    ) -> tuple[int | None, int | None]:
        files = self._cr_files(conn, cr_row)
        if files and not files[-1]["test_path"]:
            handoff = conn.execute(
                f"SELECT handoff_id FROM handoffs WHERE file_id IN ({in_clause(files)}) "
                "AND created_at >= ? AND handoff_id > ? AND state IN ('submitted', 'approved') "
                "ORDER BY handoff_id DESC LIMIT 1",
                (
                    *(f["file_id"] for f in files),
                    cr_row["accepted_at"],
                    cr_row["evidence_handoff_id"] or 0,
                ),
            ).fetchone()
            if handoff is None:
                raise LedgerError(
                    f"{cr_row['path']} has no test_path, so its evidence is a handoff of the "
                    "file submitted since acceptance, and none exists; the file's Coder makes "
                    "the change and calls handoff_submit first"
                )
            return None, handoff["handoff_id"]
        return self._cr_test_evidence(conn, cr_row, files, recipient_role, c), None

    def _cr_test_evidence(
        self,
        conn: sqlite3.Connection,
        cr_row: sqlite3.Row,
        files: list[sqlite3.Row],
        recipient_role: str,
        c: Caller,
    ) -> int:
        targets = self._cr_targets(files, cr_row)
        placeholders = in_clause(targets)
        # A failed verification returns the request to accepted with its old evidence still
        # recorded; the next completion needs evidence newer than that.
        floor = cr_row["evidence_test_run_id"] or 0
        if cr_row["accepted_test_run_id"] is None:
            since, since_value = "created_at > ?", cr_row["accepted_at"]
        else:
            since, since_value = "test_run_id > ?", cr_row["accepted_test_run_id"]

        if recipient_role == "coder":
            candidates = conn.execute(
                f"SELECT * FROM test_runs WHERE scope = 'file' AND target IN ({placeholders}) "
                f"AND agent_id = ? AND {since} AND test_run_id > ? "
                "ORDER BY test_run_id DESC",
                (*targets, c.agent_id, since_value, floor),
            ).fetchall()
            for candidate in candidates:
                if test_run_passed(candidate):
                    return candidate["test_run_id"]
            raise LedgerError(
                f"no passing test run of {cr_row['path']} by {c.name} since acceptance; "
                "call tests_run(scope='file') first"
            )

        candidates = conn.execute(
            f"SELECT * FROM test_runs WHERE scope = 'file' AND target IN ({placeholders}) "
            f"AND {since} AND test_run_id > ? ORDER BY test_run_id DESC",
            (*targets, since_value, floor),
        ).fetchall()
        for candidate in candidates:
            if test_run_passed(candidate):
                return candidate["test_run_id"]
        handoff = conn.execute(
            f"SELECT * FROM handoffs WHERE file_id IN ({in_clause(files)}) "
            "AND state = 'approved' AND decided_at > ? ORDER BY handoff_id DESC LIMIT 1",
            (*(f["file_id"] for f in files), cr_row["accepted_at"]),
        ).fetchone()
        if handoff is not None and (handoff["test_run_id"] or 0) > floor:
            return handoff["test_run_id"]
        raise LedgerError(
            f"no passing test run or approved handoff for {cr_row['path']} since acceptance"
        )

    def _stands_in_for_recipient(
        self, conn: sqlite3.Connection, cr_row: sqlite3.Row, c: Caller
    ) -> bool:
        recipient = conn.execute(
            "SELECT * FROM agents WHERE agent_id = ?", (cr_row["to_agent_id"],)
        ).fetchone()
        if recipient is None or recipient["ended_at"] is None:
            return False
        heir = self.nearest_live_agent(conn, recipient["agent_id"])
        return heir is not None and heir["agent_id"] == c.agent_id

    @staticmethod
    def _consume_cr_override(conn: sqlite3.Connection, c: Caller, cr_id: int) -> int | None:
        # The Oracle words the rule and target freely: `cr_complete` with an optional
        # ": <description>" suffix, and a target that starts with "CR <cr_id>".
        target = re.compile(rf"\s*CR\s*{cr_id}(?!\d)", re.IGNORECASE)
        rows = conn.execute(
            "SELECT override_id, target FROM overrides WHERE run_id = ? AND target_agent_name = ? "
            "AND (rule = 'cr_complete' OR rule LIKE 'cr_complete:%') AND used_at IS NULL "
            "ORDER BY created_at, override_id",
            (c.run_id, c.name),
        ).fetchall()
        for row in rows:
            if target.match(row["target"]):
                conn.execute(
                    f"UPDATE overrides SET used_at = {NOW} WHERE override_id = ?",
                    (row["override_id"],),
                )
                return row["override_id"]
        return None

    def cr_complete(self, caller: str, agent_id: str, cr_id: int, notes: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            row = conn.execute("SELECT * FROM change_requests WHERE cr_id = ?", (cr_id,)).fetchone()
            if row is None:
                raise LedgerError(f"unknown cr_id {cr_id!r}")
            if row["to_agent_id"] != c.agent_id and not self._stands_in_for_recipient(conn, row, c):
                raise LedgerError(f"{caller!r} is not the recipient of change request {cr_id}")
            if row["state"] != "accepted":
                raise LedgerError(f"change request {cr_id} is {row['state']}, not accepted")

            try:
                test_run_id, handoff_id = self._cr_evidence(conn, row, c.role, c)
            except LedgerError:
                override_id = self._consume_cr_override(conn, c, cr_id)
                if override_id is None:
                    raise
                test_run_id = handoff_id = None
                notes = f"{notes}\nCompleted under override {override_id}."
            conn.execute(
                f"UPDATE change_requests SET state = 'completed', completed_at = {NOW}, "
                "completion_notes = ?, evidence_test_run_id = ?, evidence_handoff_id = ? "
                "WHERE cr_id = ?",
                (notes, test_run_id, handoff_id, cr_id),
            )
            wakeup = self._owe_wakeup(
                conn,
                c,
                row["from_agent_id"],
                "cr_complete",
                f"Change request {cr_id} for {row['path']} is completed; verify it with cr_verify.",
            )

        result = row_dict(self.conn, "change_requests", "cr_id", cr_id)
        result["next"] = self.next_step(wakeup)
        return result

    def cr_verify(self, caller: str, agent_id: str, cr_id: int, ok: bool, notes: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            row = conn.execute("SELECT * FROM change_requests WHERE cr_id = ?", (cr_id,)).fetchone()
            if row is None:
                raise LedgerError(f"unknown cr_id {cr_id!r}")
            if row["state"] != "completed":
                raise LedgerError(f"change request {cr_id} is {row['state']}, not completed")
            verifier = self.nearest_live_agent(conn, row["from_agent_id"])
            if verifier is None or verifier["agent_id"] != c.agent_id:
                expected = verifier["name"] if verifier is not None else "nobody live"
                raise LedgerError(
                    f"only the requester or its nearest live ancestor may verify change "
                    f"request {cr_id}; expected {expected!r}"
                )

            wakeup = None
            if ok:
                conn.execute(
                    f"UPDATE change_requests SET state = 'verified', verified_at = {NOW}, "
                    "verify_notes = ? WHERE cr_id = ?",
                    (notes, cr_id),
                )
            else:
                conn.execute(
                    "UPDATE change_requests SET state = 'accepted', verify_notes = ? "
                    "WHERE cr_id = ?",
                    (notes, cr_id),
                )
                wakeup = self._owe_wakeup(
                    conn,
                    c,
                    row["to_agent_id"],
                    "cr_verify",
                    f"Change request {cr_id} for {row['path']} failed verification; "
                    "read the notes with cr_list and fix it.",
                )

        result = row_dict(self.conn, "change_requests", "cr_id", cr_id)
        result["next"] = self.next_step(wakeup)
        return result

    def cr_list(self, caller: str, agent_id: str, state: str | None = None) -> list[dict]:
        c = resolve(self.conn, caller, agent_id)
        if c.role == "oracle":
            query = "SELECT * FROM change_requests WHERE run_id = ?"
            params: list[object] = [c.run_id]
        else:
            query = (
                "SELECT * FROM change_requests WHERE run_id = ? "
                "AND (from_agent_id = ? OR to_agent_id = ?)"
            )
            params = [c.run_id, c.agent_id, c.agent_id]
        if state is not None:
            query += " AND state = ?"
            params.append(state)
        query += " ORDER BY cr_id"
        return dict_rows(self.conn.execute(query, params))

    # -- Departures and shortfalls --------------------------------------------

    def _departure_scope(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> tuple[int | None, int | None]:
        return work_scope(conn, row["file_id"], row["agent_id"])

    def _blocking_departures(
        self,
        conn: sqlite3.Connection,
        states: tuple[str, ...],
        *,
        run_id: int | None = None,
        module_id: int | None = None,
        phase_id: int | None = None,
    ) -> list[sqlite3.Row]:
        rows = conn.execute(
            f"SELECT * FROM departures WHERE kind = 'departure' AND state IN ({in_clause(states)}) "
            "AND (? IS NULL OR run_id = ?) ORDER BY departure_id",
            (*states, run_id, run_id),
        ).fetchall()
        blocking = []
        for row in rows:
            # No approval can mark a departure with no file reworked, so its pushback is final.
            if row["state"] == "pushed_back" and row["file_id"] is None:
                continue
            row_module, row_phase = self._departure_scope(conn, row)
            if module_id is not None and row_module != module_id:
                continue
            if phase_id is not None and row_phase != phase_id:
                continue
            blocking.append(row)
        return blocking

    def _level_agent(
        self, conn: sqlite3.Connection, row: sqlite3.Row, level: str
    ) -> sqlite3.Row | None:
        module_id, phase_id = self._departure_scope(conn, row)
        if level == "lead":
            scope_column, scope_id = "module_id", module_id
        elif level == "manager":
            scope_column, scope_id = "phase_id", phase_id
        else:
            scope_column, scope_id = "run_id", row["run_id"]
        return conn.execute(
            f"SELECT * FROM agents WHERE role = ? AND {scope_column} = ? AND ended_at IS NULL "
            "ORDER BY started_at DESC LIMIT 1",
            (level, scope_id),
        ).fetchone()

    def _level_label(self, conn: sqlite3.Connection, row: sqlite3.Row, level: str) -> str:
        agent = self._level_agent(conn, row, level)
        title = _ROLE_TITLE[level]
        if agent is None:
            return f"the {title}, which is not live"
        return f"the {title} ({agent['name']})"

    def _describe_waits(self, conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> str:
        waits = []
        for row in rows:
            if row["state"] == "pushed_back":
                waits.append(
                    f"{row['departure_id']} is pushed back and waits on the reworked file's "
                    "approval"
                )
            else:
                label = self._level_label(conn, row, row["level"] or "oracle")
                waits.append(
                    f"{row['departure_id']} is {row['state']} and waits on {label} to call "
                    "departure_decide"
                )
        return "; ".join(waits)

    def departure_record(
        self,
        caller: str,
        agent_id: str,
        body: str,
        file_id: int | None = None,
        guideline_id: int | None = None,
    ) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "coder", "lead", "manager", "oracle")

            if c.role == "coder":
                if file_id is None:
                    file_id = c.file_id
                if file_id != c.file_id:
                    raise LedgerError(f"{caller!r} may record a departure only for its own file")
            elif file_id is not None:
                file_row = conn.execute(
                    "SELECT m.module_id, m.phase_id FROM files f "
                    "JOIN modules m ON m.module_id = f.module_id WHERE f.file_id = ?",
                    (file_id,),
                ).fetchone()
                if file_row is None:
                    raise LedgerError(f"unknown file_id {file_id!r}")
                if c.role == "lead" and file_row["module_id"] != c.module_id:
                    raise LedgerError(f"{caller!r} may record a departure only for its own module")
                if c.role == "manager" and file_row["phase_id"] != c.phase_id:
                    raise LedgerError(f"{caller!r} may record a departure only for its own phase")

            handoff_id = None
            if file_id is not None and c.role == "coder":
                handoff_row = conn.execute(
                    "SELECT handoff_id FROM handoffs WHERE file_id = ? AND agent_id = ? "
                    "AND state = 'submitted' ORDER BY handoff_id DESC LIMIT 1",
                    (file_id, c.agent_id),
                ).fetchone()
                if handoff_row is not None:
                    handoff_id = handoff_row["handoff_id"]

            level = _FIRST_LEVEL.get(c.role)
            if level is None:
                cur = conn.execute(
                    "INSERT INTO departures (run_id, agent_id, guideline_id, file_id, handoff_id, "
                    "kind, state, body, signed_off_at) "
                    f"VALUES (?, ?, ?, ?, ?, 'departure', 'signed_off', ?, {NOW})",
                    (c.run_id, c.agent_id, guideline_id, file_id, handoff_id, body),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO departures (run_id, agent_id, guideline_id, file_id, handoff_id, "
                    "kind, state, body, level) VALUES (?, ?, ?, ?, ?, 'departure', 'open', ?, ?)",
                    (c.run_id, c.agent_id, guideline_id, file_id, handoff_id, body, level),
                )
            departure_id = cur.lastrowid

        return self._departure_dict(departure_id)

    def _departure_dict(self, departure_id: int | None) -> dict:
        result = row_dict(self.conn, "departures", "departure_id", departure_id)
        result["decisions"] = dict_rows(
            self.conn.execute(
                "SELECT d.*, a.name AS agent_name FROM departure_decisions d "
                "LEFT JOIN agents a ON a.agent_id = d.agent_id "
                "WHERE d.departure_id = ? ORDER BY d.decision_id",
                (departure_id,),
            )
        )
        return result

    def departure_decide(
        self,
        caller: str,
        agent_id: str,
        departure_id: int,
        decision: Literal["agree", "push_back"],
        reason: str,
        solution: str | None = None,
    ) -> dict:
        if decision not in ("agree", "push_back"):
            raise LedgerError(f"unknown decision {decision!r}; use 'agree' or 'push_back'")
        if not reason.strip():
            raise LedgerError("a decision needs a non-empty reason")
        if decision == "push_back" and not (solution or "").strip():
            raise LedgerError("a pushback needs a suggested solution")

        wakeup = None
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            row = conn.execute(
                "SELECT * FROM departures WHERE departure_id = ?", (departure_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(f"unknown departure_id {departure_id!r}")
            if row["kind"] != "departure":
                raise LedgerError(f"departure {departure_id} is a {row['kind']!r}, not a departure")
            if row["state"] not in _PENDING_STATES or row["level"] is None:
                raise LedgerError(
                    f"departure {departure_id} is {row['state']}; no decision is pending"
                )

            level = row["level"]
            module_id, phase_id = self._departure_scope(conn, row)
            in_scope = (
                (level == "lead" and c.module_id == module_id)
                or (level == "manager" and c.phase_id == phase_id)
                or (level == "oracle" and c.run_id == row["run_id"])
            )
            if c.role != level or not in_scope:
                raise LedgerError(
                    f"departure {departure_id} is {row['state']} and waits on "
                    f"{self._level_label(conn, row, level)}; {caller!r} may not decide it"
                )

            conn.execute(
                "INSERT INTO departure_decisions (departure_id, role, agent_id, decision, reason, "
                "solution) VALUES (?, ?, ?, ?, ?, ?)",
                (departure_id, c.role, c.agent_id, decision, reason, solution),
            )
            if decision == "agree":
                new_state = _AGREED_STATE[level]
                conn.execute(
                    "UPDATE departures SET state = ?, level = ?, decided_by = ?, "
                    f"decision_reason = ?, decided_at = {NOW}, "
                    f"signed_off_at = CASE WHEN ? = 'signed_off' THEN {NOW} END "
                    "WHERE departure_id = ?",
                    (new_state, _NEXT_LEVEL[level], c.agent_id, reason, new_state, departure_id),
                )
            else:
                conn.execute(
                    "UPDATE departures SET state = 'pushed_back', level = NULL, decided_by = ?, "
                    f"decision_reason = ?, solution = ?, decided_at = {NOW} "
                    "WHERE departure_id = ?",
                    (c.agent_id, reason, solution, departure_id),
                )
                file_row = (
                    conn.execute(
                        "SELECT * FROM files WHERE file_id = ?", (row["file_id"],)
                    ).fetchone()
                    if row["file_id"] is not None
                    else None
                )
                lead_returns_it = (
                    level == "lead" and file_row is not None and file_row["released_at"] is None
                )
                if not lead_returns_it:
                    wakeup = self._resume_chain(
                        conn, c, row, file_row, phase_id, reason, solution or ""
                    )

        result = self._departure_dict(departure_id)
        result["next"] = self.next_step(wakeup)
        return result

    def _departure_chain(
        self, conn: sqlite3.Connection, c: Caller, row: sqlite3.Row, file_row: sqlite3.Row | None
    ) -> list[sqlite3.Row]:
        start_id = row["agent_id"]
        if file_row is not None:
            coder = None
            if row["handoff_id"] is not None:
                coder = conn.execute(
                    "SELECT a.agent_id FROM handoffs h JOIN agents a ON a.agent_id = h.agent_id "
                    "WHERE h.handoff_id = ?",
                    (row["handoff_id"],),
                ).fetchone()
            if coder is None:
                coder = conn.execute(
                    "SELECT agent_id FROM agents WHERE file_id = ? AND role = 'coder' "
                    "ORDER BY started_at DESC LIMIT 1",
                    (file_row["file_id"],),
                ).fetchone()
            if coder is not None:
                start_id = coder["agent_id"]

        chain: list[sqlite3.Row] = []
        for agent in parent_chain(conn, start_id):
            if agent["role"] not in ROLE_RANK or ROLE_RANK[agent["role"]] >= ROLE_RANK[c.role]:
                break
            chain.append(agent)
        chain.reverse()
        return chain

    def _unrelease_agent(self, conn: sqlite3.Connection, agent: sqlite3.Row, reason: str) -> None:
        if agent["ended_at"] is None:
            if agent["state"] == "handed_up":
                conn.execute(
                    "UPDATE agents SET state = 'idle' WHERE agent_id = ?", (agent["agent_id"],)
                )
                self._log_event(conn, agent["agent_id"], agent["state"], "idle", reason)
            elif agent["state"] == "parked" and agent["state_before_park"] == "handed_up":
                conn.execute(
                    "UPDATE agents SET state_before_park = 'idle' WHERE agent_id = ?",
                    (agent["agent_id"],),
                )
                self._log_event(conn, agent["agent_id"], "parked", "parked", reason)
            return
        clash = conn.execute(
            "SELECT 1 FROM agents WHERE name = ? AND ended_at IS NULL AND agent_id != ?",
            (agent["name"], agent["agent_id"]),
        ).fetchone()
        if clash is not None:
            raise LedgerError(
                f"cannot resume {agent['name']!r}: a live agent already holds that name"
            )
        conn.execute(
            "UPDATE agents SET state = 'idle', ended_at = NULL, end_reason = NULL, "
            "phase_at_end = NULL, parked_at = NULL, park_reason = NULL, "
            "state_before_park = NULL WHERE agent_id = ?",
            (agent["agent_id"],),
        )
        self._log_event(conn, agent["agent_id"], agent["state"], "idle", reason)

    def _reopen_file(
        self, conn: sqlite3.Connection, c: Caller, file_row: sqlite3.Row
    ) -> int | None:
        path = file_row["path"]
        if file_row["state"] == "superseded":
            raise LedgerError(f"file {file_row['file_id']} ({path}) is superseded by a later claim")
        if file_row["released_at"] is not None:
            clash = conn.execute(
                "SELECT owner_agent_id FROM files WHERE path = ? AND released_at IS NULL "
                "AND file_id != ?",
                (path, file_row["file_id"]),
            ).fetchone()
            if clash is not None:
                raise LedgerError(
                    f"{path!r} has a live claim for {clash['owner_agent_id']!r}; the file "
                    "cannot reopen for rework until that claim is released"
                )
            conn.execute(
                "UPDATE files SET state = 'returned', released_at = NULL WHERE file_id = ?",
                (file_row["file_id"],),
            )
            settle.sync_products(conn, file_row["file_id"], "returned", released="clear")
            return None
        submitted = conn.execute(
            "SELECT handoff_id FROM handoffs WHERE file_id = ? AND state = 'submitted' "
            "ORDER BY handoff_id DESC LIMIT 1",
            (file_row["file_id"],),
        ).fetchone()
        if submitted is None:
            return None
        conn.execute(
            f"UPDATE handoffs SET state = 'returned', decided_at = {NOW}, decided_by = ? "
            "WHERE file_id = ? AND state = 'submitted'",
            (c.agent_id, file_row["file_id"]),
        )
        conn.execute(
            "UPDATE files SET state = 'returned' WHERE file_id = ?", (file_row["file_id"],)
        )
        settle.sync_products(conn, file_row["file_id"], "returned")
        return submitted["handoff_id"]

    def _resume_chain(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        row: sqlite3.Row,
        file_row: sqlite3.Row | None,
        phase_id: int | None,
        reason: str,
        solution: str,
    ) -> dict | None:
        departure_id = row["departure_id"]
        chain = self._departure_chain(conn, c, row, file_row)
        where = f" on {file_row['path']}" if file_row is not None else ""
        event = f"departure_decide: departure {departure_id} pushed back by {c.name}"

        if file_row is not None:
            returned_handoff = self._reopen_file(conn, c, file_row)
            next_round = conn.execute(
                "SELECT COALESCE(MAX(round), 0) + 1 AS n FROM attempts WHERE file_id = ?",
                (file_row["file_id"],),
            ).fetchone()["n"]
            conn.execute(
                "INSERT INTO attempts (file_id, handoff_id, issue_ids_json, targeted_json, "
                "round) VALUES (?, ?, ?, '[]', ?)",
                (
                    file_row["file_id"],
                    returned_handoff or row["handoff_id"],
                    json.dumps([f"Departure {departure_id} pushed back: {solution}"]),
                    next_round,
                ),
            )
            conn.execute(
                "UPDATE modules SET state = 'returned' WHERE module_id = ?",
                (file_row["module_id"],),
            )
        if phase_id is not None:
            conn.execute(
                "UPDATE phases SET state = 'working' WHERE phase_id = ? AND state = 'handed_up'",
                (phase_id,),
            )

        for agent in chain:
            self._unrelease_agent(conn, agent, event)

        header = [
            f"Departure {departure_id}{where} was pushed back by {c.name} ({c.role}).",
            f"Departure: {row['body']}",
            f"Reason: {reason}",
            f"Solution: {solution}",
        ]
        wakeup = None
        upper = c
        for index, agent in enumerate(chain):
            child = chain[index + 1] if index + 1 < len(chain) else None
            if child is not None:
                action = (
                    f"Wake {child['name']} as the Stop hook asks; the reworked file comes back "
                    "up through the normal reviews."
                )
                pointer_action = "pass the wake-up down"
            elif agent["role"] == "coder":
                action = (
                    "Try the solution, then follow your normal order of work and hand off again."
                )
                pointer_action = "try the solution"
            else:
                action = "Apply the solution in your own scope."
                pointer_action = "apply the solution"
            conn.execute(
                "INSERT INTO messages (run_id, from_name, to_name, body) VALUES (?, ?, ?, ?)",
                (c.run_id, c.name, agent["name"], "\n".join([*header, action])),
            )
            owed = self._owe_wakeup(
                conn,
                upper,
                agent["agent_id"],
                "departure_decide",
                f"Departure {departure_id}{where} was pushed back by {c.name}; read it with "
                f"message_inbox and {pointer_action}.",
            )
            if index == 0:
                wakeup = owed
            upper = caller_of(agent)
        return wakeup

    def shortfall_record(
        self, caller: str, agent_id: str, body: str, file_id: int | None = None
    ) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            cur = conn.execute(
                "INSERT INTO departures (run_id, agent_id, file_id, kind, state, body) "
                "VALUES (?, ?, ?, 'shortfall', 'recorded', ?)",
                (c.run_id, c.agent_id, file_id, body),
            )
            shortfall_id = cur.lastrowid

        return row_dict(self.conn, "departures", "departure_id", shortfall_id)
