from __future__ import annotations

import difflib
import json
import re
import sqlite3
import time
from pathlib import Path, PurePosixPath
from typing import Literal

from . import graph, notify, rekey, rubric, settle, testlog, testrun, versions
from .agreements import test_run_passed, work_scope
from .db import (
    NOW,
    REGRESSED_REVIEW,
    dict_rows,
    in_clause,
    ledger_path,
    open_readonly,
    row_dict,
    write_tx,
)
from .drive import findings_named, open_findings
from .host import LedgerHost
from .identity import (
    ROLE_RANK,
    Caller,
    LedgerError,
    ledger_errors,
    parent_chain,
    require_role,
    resolve,
)
from .queries import logical_state
from .rubric import Rating
from .second_review import (
    CANNOT_FIX,
    FIXED,
    NO_CHANGE,
    RESULTS,
    active_review,
    changed_paths,
    check_marks,
    require_no_running_review,
    requirements_of,
    weakened_test,
)
from .settings import command_line
from .testing import (
    build_command,
    head_content,
    holds_only,
    path_prefix,
    plan_parts,
    summarize_output,
    tree_fingerprint,
)

_SCOPE_ROLE = {"file": "coder", "module": "lead", "phase": "manager", "full": "oracle"}
_PARENT_ROLE = {"manager": "oracle", "lead": "manager", "coder": "lead"}
_DEFERRAL_LEVEL = {
    "file": "lead",
    "module": "lead",
    "cross_module": "manager",
    "phase": "manager",
    "plan": "oracle",
    "prd": "oracle",
}
DEFERRAL_KINDS = tuple(_DEFERRAL_LEVEL)
BUILD_OUTPUT_CHARS = 2000
INLINE_WAIT_S = 20.0
_WAIT_POLL_S = 0.2
DIFF_CHARS = 20000
# Languages where one file cannot use another without naming it.
_NAMES_FILES = frozenset({".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".rs"})
_FOLDER_STEMS = frozenset({"__init__", "index", "mod"})

_SELECT_RE = re.compile(r"(?is)^\s*select\b")

_CRITERION_TEXT: dict[tuple[str, str], str] = {
    (dimension_key, criterion_key): criterion_text
    for dimension_key, _, criteria in rubric.DIMENSIONS
    for criterion_key, criterion_text in criteria
}


def agent_name(conn: sqlite3.Connection, agent_id: str | None) -> str:
    if agent_id is None:
        return "unknown"
    row = conn.execute("SELECT name FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
    return row["name"] if row is not None else agent_id


def _anchor_key(anchor: object) -> tuple[str, str]:
    if isinstance(anchor, str):
        path, _, symbol = anchor.strip().strip("`").strip().partition("#")
        return path.strip().replace("\\", "/"), symbol.strip()
    if isinstance(anchor, dict):
        path = str(anchor.get("path") or "").strip().replace("\\", "/")
        return path, str(anchor.get("symbol") or "").strip()
    raise LedgerError(f"anchor {anchor!r} must be a string or an object")


def _lead_may_upsert(
    file_of: dict[str, int], claimed: set[str], touched: set[str], after: set[str]
) -> None:
    foreign = sorted(p for p in touched if p not in file_of and p in claimed)
    if foreign:
        raise LedgerError(
            "a Lead updates only nodes whose anchors lie on its own module's files or on files "
            f"no module claims; {', '.join(foreign)} belongs to another module's claim"
        )
    if all(p in file_of for p in after) and len({file_of[p] for p in after}) < 2:
        raise LedgerError(
            "a Lead updates only nodes that span two or more files; a node on one of its "
            "module's files belongs to that file's Coder"
        )


def _reference_name(path: str) -> str:
    parsed = PurePosixPath(path)
    return parsed.parent.name if parsed.stem in _FOLDER_STEMS else parsed.stem


def _criterion_text(dimension: str, criterion: str) -> str:
    return _CRITERION_TEXT.get((dimension, criterion), f"{dimension}.{criterion}")


# Marks attempt_record writes on what a regression discarded.
_REGRESSED_REVIEW = REGRESSED_REVIEW
_REGRESSED_HANDOFF = "regressed: restored by attempt_record"
# A Lead's score, or a reviewing Coder's score of a file it did not change.
_GATE_REVIEW = "kind IN ('lead', 'review')"
# accept_incomplete and closing a run overwrite decided_notes, so the handoff's Lead review
# carries the mark too. decided_notes covers a review that names no handoff.
_IS_REGRESSED = (
    "(h.decided_notes IS ? OR EXISTS (SELECT 1 FROM reviews r WHERE r.handoff_id = "
    f"h.handoff_id AND r.{_GATE_REVIEW} AND r.details_json IS ?))"
)

ISSUE_OPEN_ROUND = {"manager": 2, "oracle": 3}


def escalation_target(chain: list[sqlite3.Row], next_round: int) -> sqlite3.Row:
    target_role = "manager" if next_round == ISSUE_OPEN_ROUND["manager"] else "oracle"
    return next((a for a in chain if a["role"] == target_role), chain[-1])


def _regressed(conn: sqlite3.Connection, handoff_id: int) -> bool:
    row = conn.execute(
        f"SELECT 1 FROM handoffs h WHERE h.handoff_id = ? AND {_IS_REGRESSED}",
        (handoff_id, _REGRESSED_HANDOFF, _REGRESSED_REVIEW),
    ).fetchone()
    return row is not None


def latest_lead_review(
    conn: sqlite3.Connection, file_id: int, handoff_id: int | None = None
) -> sqlite3.Row | None:
    if handoff_id is None:
        return conn.execute(
            f"SELECT * FROM reviews WHERE file_id = ? AND {_GATE_REVIEW} "
            "ORDER BY review_id DESC LIMIT 1",
            (file_id,),
        ).fetchone()
    # A review names its handoff. Only a review from before that column existed falls back to
    # the handoff's timestamp, which can tie with a neighbour's, so it is matched last.
    handoff = conn.execute(
        "SELECT created_at FROM handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()
    return conn.execute(
        f"SELECT * FROM reviews WHERE file_id = ? AND {_GATE_REVIEW} AND (handoff_id = ? "
        "OR (handoff_id IS NULL AND created_at >= ?)) ORDER BY review_id DESC LIMIT 1",
        (file_id, handoff_id, handoff["created_at"] if handoff is not None else None),
    ).fetchone()


def _phase_name_at(conn: sqlite3.Connection, phase_id: int | None) -> str | None:
    if phase_id is None:
        return None
    phase_row = conn.execute("SELECT name FROM phases WHERE phase_id = ?", (phase_id,)).fetchone()
    return phase_row["name"] if phase_row is not None else None


_RUN_FIELDS = ("run_id", "state", "outcome", "branch", "plugin_version", "started_at")


def run_summary(run: sqlite3.Row | dict, include_prd: bool = False) -> dict:
    row = dict(run)
    summary = {key: row.get(key) for key in _RUN_FIELDS}
    if row.get("repo_check_json"):
        summary["repo_check"] = json.loads(row["repo_check_json"])
    if include_prd:
        summary["prd"] = row.get("prd")
    return summary


def agent_names(conn: sqlite3.Connection, run_id: int) -> dict[str, str]:
    return {
        row["agent_id"]: row["name"]
        for row in conn.execute("SELECT agent_id, name FROM agents WHERE run_id = ?", (run_id,))
    }


def fix_briefs(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    return [
        {
            "brief_id": b["brief_id"],
            "child_name": b["child_name"],
            "child_role": b["child_role"],
            "findings": findings_named(conn, json.loads(b["finding_ids_json"])),
        }
        for b in conn.execute(
            "SELECT brief_id, child_name, child_role, finding_ids_json FROM briefs "
            "WHERE run_id = ? AND finding_ids_json IS NOT NULL AND voided_at IS NULL "
            "ORDER BY brief_id",
            (run_id,),
        )
    ]


def build_summary(row: sqlite3.Row) -> dict | None:
    if not row["build_command"]:
        return None
    exit_code = row["build_exit_code"]
    if exit_code is None:
        state = "running" if row["state"] == "running" else "not run"
    elif exit_code == 0:
        state = "passed"
    else:
        state = "timed out" if exit_code == -1 else "failed"
    summary = {"command": row["build_command"], "state": state, "exit_code": exit_code}
    if state in ("failed", "timed out"):
        summary["output"] = (row["build_output"] or "")[-BUILD_OUTPUT_CHARS:]
    return summary


def test_run_result(row: sqlite3.Row) -> dict:
    ok = test_run_passed(row)
    output = row["output"] or ""
    result = {
        "reused": row["reused_from"] is not None,
        "test_run_id": row["test_run_id"],
        "state": row["state"],
        "scope": row["scope"],
        "target": row["target"],
        "command": row["command"],
        "exit_code": row["exit_code"],
        "passed": row["passed"],
        "failed": row["failed"],
        "skipped": row["skipped"],
        "allowed_skipped": row["allowed_skipped"],
        "errors": row["errors"],
        "output_chars": len(output),
        "duration_ms": row["duration_ms"],
        "ok": ok,
        "reason": None if ok else row["reason"],
    }
    if row["reused_from"] is not None:
        result["reused_from"] = row["reused_from"]
    build = build_summary(row)
    if build is not None:
        result["build"] = build
    if row["state"] == "running":
        result["reason"] = "still running"
        result["next"] = (
            f"The suite runs in its own process under the ledger server, bounded by "
            f"test_timeout_s ({row['timeout_s']} s). End your turn: a wake-up names the result "
            f"once it is recorded. test_run_get(test_run_id={row['test_run_id']}) reads it."
        )
    return result


def _insert_version(
    conn: sqlite3.Connection, file_id: int, agent_id: str, saved: dict
) -> int | None:
    cur = conn.execute(
        "INSERT INTO versions (file_id, agent_id, content, sha256, stored_path, deleted) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            file_id,
            agent_id,
            saved["content"],
            saved["sha256"],
            saved["stored_path"],
            saved["deleted"],
        ),
    )
    return cur.lastrowid


def _attach_departures(
    conn: sqlite3.Connection, c: Caller, file_id: int, handoff_id: int | None, bodies: list[str]
) -> None:
    conn.execute(
        "UPDATE departures SET handoff_id = ? WHERE file_id = ? AND handoff_id IS NULL "
        "AND kind = 'departure' AND state = 'open' AND level = 'lead'",
        (handoff_id, file_id),
    )
    for body in bodies:
        conn.execute(
            "INSERT INTO departures (run_id, agent_id, file_id, handoff_id, kind, "
            "state, body, level) VALUES (?, ?, ?, ?, 'departure', 'open', ?, 'lead')",
            (c.run_id, c.agent_id, file_id, handoff_id, body),
        )


def _supersede_handoffs(
    conn: sqlite3.Connection, file_id: int, handoff_id: int | None
) -> tuple[list[int], list[dict]]:
    earlier = [
        row["handoff_id"]
        for row in conn.execute(
            "SELECT handoff_id FROM handoffs WHERE file_id = ? AND state = 'submitted' "
            "AND handoff_id != ? ORDER BY handoff_id",
            (file_id, handoff_id),
        )
    ]
    if not earlier:
        return [], []
    marks = in_clause(earlier)
    conn.execute(
        "UPDATE handoffs SET state = 'superseded', "
        "decided_notes = CASE WHEN decided_notes IS ? THEN decided_notes ELSE ? END "
        f"WHERE handoff_id IN ({marks})",
        (_REGRESSED_HANDOFF, f"Superseded by handoff {handoff_id}.", *earlier),
    )
    open_departures = dict_rows(
        conn.execute(
            "SELECT departure_id, body FROM departures WHERE kind = 'departure' "
            f"AND state = 'open' AND level = 'lead' AND handoff_id IN ({marks}) "
            "ORDER BY departure_id",
            earlier,
        )
    )
    conn.execute(
        "UPDATE departures SET state = 'superseded', level = NULL, "
        f"decided_at = {NOW}, decision_reason = ? "
        "WHERE kind = 'departure' AND state = 'open' AND level = 'lead' "
        f"AND handoff_id IN ({marks})",
        (f"Handoff {handoff_id} replaced the handoff this departure was recorded on.", *earlier),
    )
    return earlier, open_departures


def live_agents(conn: sqlite3.Connection, run_id: int) -> list[dict]:
    names = agent_names(conn, run_id)
    rows = conn.execute(
        "SELECT name, role, state, current_activity, parent_agent_id, model, actual_model, "
        "effort, "
        "session_name, last_heartbeat_at, park_reason FROM agents "
        "WHERE run_id = ? AND ended_at IS NULL ORDER BY started_at",
        (run_id,),
    ).fetchall()
    agents = []
    for row in rows:
        agent = dict(row)
        agent["parent"] = names.get(agent.pop("parent_agent_id"))
        if agent["state"] == "parked":
            agent["session"] = "closed"
        agents.append({key: value for key, value in agent.items() if value is not None})
    return agents


_AFTER_DECISION = {
    "returned": "It was returned: wait for the Coder's new handoff, then decide that one.",
    "approved": "It is already approved, and an approval is final.",
    "incomplete": "It was accepted as incomplete, and that decision is final.",
}


class ReviewMixin(LedgerHost):
    # -- Shared helpers ---------------------------------------------------

    def _lead_file(self, c: Caller, file_id: int) -> sqlite3.Row:
        file_row = self.conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
        if file_row is None or c.module_id != file_row["module_id"]:
            raise LedgerError(f"{c.name!r} is not the Lead of this file's module")
        return file_row

    def _lead_handoff(
        self, c: Caller, handoff_id: int, *, decision: bool = False
    ) -> tuple[sqlite3.Row, sqlite3.Row]:
        handoff_row = self.conn.execute(
            "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
        ).fetchone()
        if handoff_row is None:
            raise LedgerError(f"unknown handoff_id {handoff_id!r}")
        state = handoff_row["state"]
        if state == "superseded":
            raise LedgerError(
                f"handoff {handoff_id} is superseded by a later handoff of the file; "
                "review that one"
            )
        if decision and state != "submitted":
            advice = _AFTER_DECISION.get(state, "Decide the file's latest submitted handoff.")
            raise LedgerError(
                f"handoff {handoff_id} is {state}, and a Lead decides only a submitted handoff. "
                f"{advice}"
            )
        file_row = self._lead_file(c, handoff_row["file_id"])
        if decision:
            require_no_running_review(self.conn, handoff_id)
        return handoff_row, file_row

    def _ratings_for(self, review_id: int) -> list[Rating]:
        rows = self.conn.execute(
            "SELECT dimension, criterion, value, reason FROM scores WHERE review_id = ?",
            (review_id,),
        ).fetchall()
        return [Rating(r["dimension"], r["criterion"], r["value"], r["reason"], None) for r in rows]

    def _scores_for(self, review_id: int) -> dict[str, float]:
        return rubric.dimension_scores(self._ratings_for(review_id))

    def _file_at_last_round(self, file_id: int) -> bool:
        # attempts.round is a per-file return counter, unlike the per-issue issues.round,
        # so a dimension with no open issue still needs a file-level measure: the full
        # escalation budget, rounds * attempts_per_round.
        escalation = self.settings.escalation
        budget = escalation.rounds * escalation.attempts_per_round
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM attempts "
            "WHERE file_id = ? AND (outcome IS NULL OR outcome != 'improved')",
            (file_id,),
        ).fetchone()
        return row["n"] >= budget

    def _release_agent(self, conn: sqlite3.Connection, target_agent_id: str, reason: str) -> None:
        row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (target_agent_id,)).fetchone()
        if row is None or row["state"] == "released":
            return
        phase_name = _phase_name_at(conn, row["phase_id"])
        conn.execute(
            f"UPDATE agents SET state = 'released', ended_at = {NOW}, phase_at_end = ?, "
            "state_before_park = NULL WHERE agent_id = ?",
            (phase_name, target_agent_id),
        )
        self._log_event(conn, target_agent_id, row["state"], "released", reason)
        self._reassign_crs_of(conn, row)
        conn.execute(
            f"UPDATE drive_requests SET state = 'abandoned', done_at = {NOW} "
            "WHERE agent_id = ? AND state = 'open'",
            (target_agent_id,),
        )
        conn.execute(
            f"UPDATE file_waits SET closed_at = {NOW} WHERE agent_id = ? AND closed_at IS NULL",
            (target_agent_id,),
        )
        earlier = rekey.prior_ids(row["prior_session_ids"])
        if (row["bg_id"] or earlier) and row["role"] != "oracle":
            self._pending_stops.append((target_agent_id, row["bg_id"], earlier))

    # -- Tests --------------------------------------------------------------

    def tests_run(
        self,
        caller: str,
        agent_id: str,
        scope: Literal["file", "module", "phase", "full"],
        target: str | None = None,
        force: bool = False,
        include_slow: bool = False,
    ) -> dict:
        if scope not in _SCOPE_ROLE:
            raise LedgerError(f"unknown test scope {scope!r}")
        c = resolve(self.conn, caller, agent_id)
        require_role(c, _SCOPE_ROLE[scope])

        file_row = None
        if scope == "file":
            if c.file_id is None:
                raise LedgerError(f"{caller!r} has no claimed file")
            file_row = self.conn.execute(
                "SELECT * FROM files WHERE file_id = ?", (c.file_id,)
            ).fetchone()
            if file_row is None or target not in (file_row["path"], file_row["test_path"]):
                raise LedgerError(f"{caller!r} may only run tests for its own file or test file")
            self._require_under_test_cap(c.agent_id, c.file_id)

        self.adopt_run_profile(c.run_id)
        if scope == "full" and target is None:
            target = self.settings.full_target
        parts = self.test_parts_for(
            scope,
            target,
            include_slow,
            run_id=c.run_id,
            module_id=c.module_id,
            phase_id=c.phase_id,
        )
        if scope in ("module", "phase"):
            self._require_own_tests(scope, target, include_slow, c.run_id, c.module_id, c.phase_id)
        command = " ; ".join(part_command for _, part_command in parts)
        parts_json = (
            json.dumps([{"prefix": prefix, "command": text} for prefix, text in parts])
            if len(parts) > 1
            else None
        )
        build_parts = self.settings.full_build_parts() if scope == "full" else []
        build = " ; ".join(text for _, text in build_parts) or None
        build_parts_json = (
            json.dumps([{"prefix": prefix, "command": text} for prefix, text in build_parts])
            if len(build_parts) > 1
            else None
        )
        testrun.sweep(self.conn)
        if file_row is not None:
            claimed = self._file_scope_paths(file_row)
            fingerprint = tree_fingerprint(self.repo_root, claimed, whole_tree=False)
        else:
            claimed = self._claimed_paths(c.run_id)
            fingerprint = tree_fingerprint(self.repo_root, claimed)
        if not force:
            earlier = self._reusable_run(c.run_id, command, fingerprint, build)
            if earlier is not None:
                return self._record_reuse(c, scope, target, earlier)
            running = self.conn.execute(
                "SELECT test_run_id FROM test_runs WHERE run_id = ? AND agent_id = ? "
                "AND command = ? AND fingerprint IS ? AND build_command IS ? "
                "AND state = 'running' ORDER BY test_run_id DESC LIMIT 1",
                (c.run_id, c.agent_id, command, fingerprint, build),
            ).fetchone()
            if running is not None:
                return self._await_run(running["test_run_id"])

        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "INSERT INTO test_runs (run_id, agent_id, scope, target, command, "
                "command_parts_json, fingerprint, state, skip_patterns_json, claimed_json, "
                "timeout_s, build_command, build_parts_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)",
                (
                    c.run_id,
                    c.agent_id,
                    scope,
                    target,
                    command,
                    parts_json,
                    fingerprint,
                    json.dumps(self.settings.allowed_skips),
                    json.dumps(sorted(set(claimed))),
                    self.settings.test_timeout_s,
                    build,
                    build_parts_json,
                ),
            )
            test_run_id = int(cur.lastrowid or 0)
        self._launch_run(test_run_id)
        return self._await_run(test_run_id)

    def _require_under_test_cap(self, agent_id: str, file_id: int) -> None:
        cap = self.settings.escalation.test_cap
        if cap <= 0:
            return
        failed = self.conn.execute(
            "SELECT COUNT(*) FROM test_runs WHERE agent_id = ? AND scope = 'file' "
            "AND state = 'done' AND exit_code != 0 AND created_at > COALESCE("
            "(SELECT MAX(decided_at) FROM handoffs WHERE file_id = ? AND state = 'returned'), '')",
            (agent_id, file_id),
        ).fetchone()[0]
        if failed >= cap:
            raise LedgerError(
                f"this file has had {failed} failed runs, the cap (escalation.test_cap). Run no "
                "more: send your Lead one blocked message_post that says what still fails and why, "
                "then end your turn. The Lead narrows the work, accepts it as incomplete, or "
                "starts a fresh Coder."
            )

    def _require_own_tests(
        self,
        scope: str,
        target: str | None,
        include_slow: bool,
        run_id: int | None,
        module_id: int | None,
        phase_id: int | None,
    ) -> None:
        paths = self._scope_paths(scope, run_id, module_id, phase_id)
        by_path = self.settings.test_command_by_path
        for prefix, part_target in plan_parts(by_path, scope, target, paths):
            template = by_path[prefix] if prefix is not None else self.settings.test_template(scope)
            # A command with no {target} runs what it runs, and refusing it would block the gates.
            if "{target}" not in (template or ""):
                continue
            if part_target is None or not holds_only(self.repo_root, part_target, paths):
                raise LedgerError(
                    f"a {scope} run takes only your {scope}'s own tests: call tests_run once "
                    f"for each of its test files (the {scope} holds "
                    f"{', '.join(sorted(paths)) or 'no files yet'}). A folder works only when "
                    "every test file under it is yours. The Oracle runs the full suite"
                )

    def test_parts_for(
        self,
        scope: str,
        target: str | None,
        include_slow: bool = False,
        *,
        run_id: int | None = None,
        module_id: int | None = None,
        phase_id: int | None = None,
    ) -> list[tuple[str | None, str]]:
        by_path = self.settings.test_command_by_path
        if scope == "full" and target is None:
            target = self.settings.full_target
        claimed: list[str] = []
        if by_path and scope != "file":
            claimed = self._scope_paths(scope, run_id, module_id, phase_id)
        parts: list[tuple[str | None, str]] = []
        for prefix, part_target in plan_parts(by_path, scope, target, claimed):
            template = by_path[prefix] if prefix is not None else self.settings.test_template(scope)
            if not template:
                raise LedgerError("no test command in the profile")
            if (
                prefix is None
                and scope == "full"
                and part_target is None
                and "{target}" in template
            ):
                raise LedgerError(
                    "a full run needs a target, and full_target is not set: set full_target in "
                    ".claude/sentinel-swarm.local.md to the folder that holds the tests, such "
                    "as tests, or pass target"
                )
            command = build_command(template, part_target, self.settings.slow_tests, include_slow)
            parts.append((prefix, command))
        return parts

    def test_command_for(
        self,
        scope: str,
        target: str | None,
        include_slow: bool = False,
        *,
        run_id: int | None = None,
        module_id: int | None = None,
        phase_id: int | None = None,
    ) -> str:
        parts = self.test_parts_for(
            scope, target, include_slow, run_id=run_id, module_id=module_id, phase_id=phase_id
        )
        return " ; ".join(command for _, command in parts)

    def _scope_paths(
        self, scope: str, run_id: int | None, module_id: int | None, phase_id: int | None
    ) -> list[str]:
        clause, value = {
            "module": ("f.module_id = ?", module_id),
            "phase": ("m.phase_id = ?", phase_id),
            "full": ("p.run_id = ?", run_id),
        }[scope]
        rows = self.conn.execute(
            "SELECT f.path, f.test_path FROM files f "
            "JOIN modules m ON m.module_id = f.module_id "
            f"JOIN phases p ON p.phase_id = m.phase_id WHERE {clause} AND f.state != 'superseded'",
            (value,),
        )
        return [path for row in rows for path in (row["path"], row["test_path"]) if path]

    def _launch_run(self, test_run_id: int) -> None:
        try:
            pid = testrun.launcher(self.repo_root, self.db_path, test_run_id)
        except OSError as exc:
            testrun.abandon(self.conn, test_run_id, f"the test runner did not start: {exc}")
            return
        if pid is not None:
            with write_tx(self.conn) as conn:
                conn.execute(
                    "UPDATE test_runs SET runner_pid = ? WHERE test_run_id = ? "
                    "AND state = 'running'",
                    (pid, test_run_id),
                )

    def _await_run(self, test_run_id: int) -> dict:
        deadline = time.monotonic() + INLINE_WAIT_S
        while True:
            row = self.conn.execute(
                "SELECT * FROM test_runs WHERE test_run_id = ?", (test_run_id,)
            ).fetchone()
            if row["state"] != "running" or time.monotonic() >= deadline:
                break
            time.sleep(_WAIT_POLL_S)
        if row["state"] != "running":
            self._take_test_wakeup(row)
        return self._test_result(row)

    def _take_test_wakeup(self, row: sqlite3.Row) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE wakeups SET sent_at = {NOW} WHERE from_agent_id = ? AND to_agent_id = ? "
                "AND reason = ? AND sent_at IS NULL AND pointer = ?",
                (
                    row["agent_id"],
                    row["agent_id"],
                    testrun.WAKE_REASON,
                    testrun.wake_pointer(row),
                ),
            )

    def _record_reuse(
        self, c: Caller, scope: str, target: str | None, earlier: sqlite3.Row
    ) -> dict:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "INSERT INTO test_runs (run_id, agent_id, scope, target, command, "
                "command_parts_json, exit_code, "
                "passed, failed, skipped, errors, allowed_skipped, output, fingerprint, "
                "reused_from, build_command, build_parts_json, build_exit_code, build_output, "
                "build_duration_ms, state, duration_ms, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                f"'done', 0, {NOW})",
                (
                    c.run_id,
                    c.agent_id,
                    scope,
                    target,
                    earlier["command"],
                    earlier["command_parts_json"],
                    earlier["exit_code"],
                    earlier["passed"],
                    earlier["failed"],
                    earlier["skipped"],
                    earlier["errors"],
                    earlier["allowed_skipped"],
                    earlier["output"],
                    earlier["fingerprint"],
                    earlier["test_run_id"],
                    earlier["build_command"],
                    earlier["build_parts_json"],
                    earlier["build_exit_code"],
                    earlier["build_output"],
                    earlier["build_duration_ms"],
                ),
            )
        row = self.conn.execute(
            "SELECT * FROM test_runs WHERE test_run_id = ?", (cur.lastrowid,)
        ).fetchone()
        return self._test_result(row)

    def _test_result(self, row: sqlite3.Row) -> dict:
        result = test_run_result(row)
        if row["state"] != "running" and not result["ok"]:
            named = self._named_commands(row["output"] or "")
            if named:
                result["commands"] = named
        return result

    def _named_commands(self, output: str) -> list[dict[str, str]]:
        return [
            {"name": command["name"], "command": command_line(command)}
            for command in self.settings.commands
            if command["name"] in output or command["run"] in output
        ]

    def _file_scope_paths(self, file_row: sqlite3.Row) -> list[str]:
        # Other Coders edit the run's other files the whole time, so a file run that hashed
        # them would never be reused and handoff_submit would wait on a fresh run every call.
        rows = [
            file_row,
            *self._products(file_row["file_id"]),
            *self.conn.execute(
                "WITH RECURSIVE deps(file_id) AS ("
                "SELECT depends_on_file_id FROM file_deps WHERE file_id = ? "
                "UNION SELECT d.depends_on_file_id FROM file_deps d "
                "JOIN deps ON d.file_id = deps.file_id) "
                "SELECT path, test_path FROM files WHERE file_id IN (SELECT file_id FROM deps)",
                (file_row["file_id"],),
            ),
        ]
        return [path for row in rows for path in (row["path"], row["test_path"]) if path]

    def uncovered_module_tests(self, module_id: int) -> list[str] | None:
        """The module's test files that still need a module run, [] when the recorded file
        runs cover them all, and None when the module has no test file."""
        module = self.conn.execute(
            "SELECT p.run_id, p.phase_id FROM modules m "
            "JOIN phases p ON p.phase_id = m.phase_id WHERE m.module_id = ?",
            (module_id,),
        ).fetchone()
        self.adopt_run_profile(module["run_id"])
        files = self.conn.execute(
            "SELECT * FROM files WHERE module_id = ? AND state != 'superseded'", (module_id,)
        ).fetchall()
        tested = [
            f
            for f in files
            if f["test_path"]
            and (f["state"] != "incomplete" or (self.repo_root / f["test_path"]).exists())
        ]
        if not tested:
            return None
        every = [f["test_path"] for f in tested]
        if self._names_an_uncovered_file(module["phase_id"], files):
            return every
        runs = {f["test_path"]: self._covering_run(module, module_id, f) for f in tested}
        owed = [test for test, row in runs.items() if row is None]
        if owed:
            return owed
        oldest = min(row["reused_from"] or row["test_run_id"] for row in runs.values() if row)
        later = self.conn.execute(
            "SELECT t.* FROM test_runs t JOIN agents a ON a.agent_id = t.agent_id "
            "WHERE t.test_run_id > ? AND t.state != 'running' AND "
            "((t.scope = 'module' AND a.module_id = ?) OR (t.scope = 'phase' AND a.phase_id = ?))",
            (oldest, module_id, module["phase_id"]),
        )
        return every if any(not test_run_passed(row) for row in later) else []

    def _covering_run(
        self, module: sqlite3.Row, module_id: int, file_row: sqlite3.Row
    ) -> sqlite3.Row | None:
        test = file_row["test_path"]
        by_path = self.settings.test_command_by_path
        prefix = path_prefix(by_path, test)
        template = by_path[prefix] if prefix else self.settings.test_template("file")
        if "{target}" not in (template or ""):
            return None
        try:
            command = self.test_command_for("file", test)
            module_command = self.test_command_for(
                "module", test, run_id=module["run_id"], module_id=module_id
            )
        except LedgerError:
            return None
        if command != module_command:
            return None
        row = self.conn.execute(
            "SELECT * FROM test_runs WHERE run_id = ? AND scope = 'file' AND target = ? "
            "AND command = ? AND state != 'running' ORDER BY test_run_id DESC LIMIT 1",
            (module["run_id"], test, command),
        ).fetchone()
        if row is None or not test_run_passed(row) or row["fingerprint"] is None:
            return None
        paths = self._file_scope_paths(file_row)
        current = tree_fingerprint(self.repo_root, paths, whole_tree=False)
        return row if row["fingerprint"] == current else None

    def _names_an_uncovered_file(self, phase_id: int, files: list[sqlite3.Row]) -> bool:
        claimed = {
            path
            for row in self.conn.execute(
                "SELECT f.path, f.test_path FROM files f "
                "JOIN modules m ON m.module_id = f.module_id "
                "WHERE m.phase_id = ? AND f.state != 'superseded'",
                (phase_id,),
            )
            for path in (row["path"], row["test_path"])
            if path
        }
        for file_row in files:
            covered = set(self._file_scope_paths(file_row))
            names = {_reference_name(p) for p in claimed - covered}
            names -= {_reference_name(p) for p in covered} | {""}
            for path in (file_row["path"], file_row["test_path"]):
                if not path or not (self.repo_root / path).is_file():
                    continue
                if PurePosixPath(path).suffix not in _NAMES_FILES:
                    if file_row["test_path"]:
                        return True
                    continue
                text = (self.repo_root / path).read_text(encoding="utf-8", errors="replace")
                if any(re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) for name in names):
                    return True
        return False

    def _claimed_paths(self, run_id: int | None) -> list[str]:
        paths = [
            path
            for row in self.conn.execute(
                "SELECT f.path, f.test_path FROM files f "
                "JOIN modules m ON m.module_id = f.module_id "
                "JOIN phases p ON p.phase_id = m.phase_id WHERE p.run_id = ?",
                (run_id,),
            )
            for path in (row["path"], row["test_path"])
            if path
        ]
        paths += [
            row["path"]
            for row in self.conn.execute(
                "SELECT mv.path FROM file_moves mv JOIN files f ON f.file_id = mv.file_id "
                "JOIN modules m ON m.module_id = f.module_id "
                "JOIN phases p ON p.phase_id = m.phase_id WHERE p.run_id = ?",
                (run_id,),
            )
        ]
        return paths

    def _moved_paths(self, file_id: int | None) -> list[str]:
        return [
            row["path"]
            for row in self.conn.execute(
                "SELECT path FROM file_moves WHERE file_id = ? ORDER BY path", (file_id,)
            )
        ]

    def _reusable_run(
        self, run_id: int | None, command: str, fingerprint: str | None, build: str | None
    ) -> sqlite3.Row | None:
        if fingerprint is None:
            return None
        for row in self.conn.execute(
            "SELECT * FROM test_runs WHERE run_id = ? AND command = ? AND fingerprint = ? "
            "AND build_command IS ? AND reused_from IS NULL AND state = 'done' "
            "ORDER BY test_run_id DESC",
            (run_id, command, fingerprint, build),
        ):
            if test_run_passed(row):
                return row
        return None

    def test_run_get(
        self,
        caller: str,
        agent_id: str,
        test_run_id: int,
        output: bool = False,
        find: str | None = None,
        from_line: int | None = None,
        to_line: int | None = None,
    ) -> dict:
        ranged = from_line is not None or to_line is not None
        if find is not None and ranged:
            raise LedgerError("pass find or from_line and to_line, not both")
        if (from_line is not None and from_line < 1) or (
            to_line is not None and to_line < (from_line or 1)
        ):
            raise LedgerError("from_line starts at 1, and to_line is not before from_line")
        c = resolve(self.conn, caller, agent_id)
        row = self.conn.execute(
            "SELECT * FROM test_runs WHERE test_run_id = ? AND run_id = ?",
            (test_run_id, c.run_id),
        ).fetchone()
        if row is None:
            raise LedgerError(f"no test run {test_run_id} in this run")
        result = {**dict(row), "ok": test_run_passed(row)}
        text = result.pop("output") or ""
        build_text = result.pop("build_output") or ""
        if (output or find or ranged) and not result["ok"] and row["state"] != "running":
            source = row["reused_from"] or row["test_run_id"]
            lines = testlog.read_lines(testlog.log_path(self.db_path, source))
            if find or ranged:
                if lines is None:
                    result["note"] = testlog.DELETED
                elif find:
                    result |= testlog.around(lines, find)
                else:
                    result |= testlog.line_range(lines, from_line, to_line)
            else:
                result["output"] = summarize_output(text, False)
                if lines is not None:
                    result["log_lines"] = len(lines)
                if "output" in (build_summary(row) or {}):
                    result["build_output"] = build_text[-BUILD_OUTPUT_CHARS:]
        named = self._test_result(row).get("commands")
        if named:
            result["commands"] = named
        return result

    # -- Code graph -----------------------------------------------------------

    def graph_upsert(self, caller: str, agent_id: str, nodes: list[dict]) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "coder", "lead", "oracle")
        claims = self._live_claims(c.run_id) if c.role != "coder" else set()
        own: set[str] = set()
        moved: set[str] = set()
        file_of: dict[str, int] = {}
        if c.role == "lead":
            for row in self.conn.execute(
                "SELECT file_id, path, test_path FROM files WHERE module_id = ? "
                "AND state NOT IN ('released', 'superseded')",
                (c.module_id,),
            ):
                for p in (row["path"], row["test_path"], *self._moved_paths(row["file_id"])):
                    if p:
                        file_of[p] = row["file_id"]
        elif c.role == "coder":
            if c.file_id is None:
                raise LedgerError(f"{caller!r} has no claimed file")
            file_row = self.conn.execute(
                "SELECT * FROM files WHERE file_id = ?", (c.file_id,)
            ).fetchone()
            if file_row is None:
                raise LedgerError(f"{caller!r} has no claimed file")
            own = {p for p in (file_row["path"], file_row["test_path"]) if p}
            moved = set(self._moved_paths(file_row["file_id"]))

        for node in nodes:
            node_id = str(node.get("id"))
            supplied = [_anchor_key(a) for a in node.get("anchors") or []]
            stored = graph.node_anchors(self.repo_root, node_id)
            after = supplied if "anchors" in node else stored
            touched = {p for p, _ in (*supplied, *stored)}
            if c.role == "coder":
                self._coder_may_upsert(node, own, moved, supplied, stored, touched)
            elif c.role == "lead":
                _lead_may_upsert(file_of, claims, touched, {p for p, _ in after})
            else:
                owned = sorted(p for p in touched if p in claims)
                if owned:
                    raise LedgerError(
                        f"the Oracle updates only nodes that no module owns; {node_id!r} anchors "
                        f"{', '.join(owned)}, which a module claims. That module's Lead updates it"
                    )

        result = graph.graph_upsert(self.repo_root, nodes)

        with write_tx(self.conn) as conn:
            row = conn.execute(
                "SELECT state FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            state = row["state"] if row is not None else None
            self._log_event(conn, agent_id, state, state or "working", "graph_upsert")

        return result

    def _live_claims(self, run_id: int | None) -> set[str]:
        claimed: set[str] = set()
        for row in self.conn.execute(
            "SELECT files.path, files.test_path FROM files "
            "JOIN modules ON modules.module_id = files.module_id "
            "JOIN phases ON phases.phase_id = modules.phase_id "
            "WHERE phases.run_id = ? AND files.released_at IS NULL "
            "AND files.state NOT IN ('released', 'superseded')",
            (run_id,),
        ):
            claimed.update(p for p in (row["path"], row["test_path"]) if p)
        return claimed

    def _coder_may_upsert(
        self,
        node: dict,
        own: set[str],
        moved: set[str],
        supplied: list[tuple[str, str]],
        stored: list[tuple[str, str]],
        touched: set[str],
    ) -> None:
        if touched <= own | moved:
            return
        refusal = (
            "a Coder updates only the nodes that anchor on its own file; ask your Lead to "
            "update a node that spans files. On a node that also anchors other files, a Coder "
            "may only add anchors on its own file, or re-record its baseline, with a node "
            'that carries just "id" and "anchors": every anchor the node has, plus its new ones'
        )
        if set(node) - {"id", "anchors"}:
            raise LedgerError(refusal)
        if "anchors" in node:
            if not {a for a in stored if a[0] not in moved} <= set(supplied):
                raise LedgerError(refusal)
            if any(path not in own for path, _ in set(supplied) - set(stored)):
                raise LedgerError(refusal)
        after = {p for p, _ in (supplied if "anchors" in node else stored)}
        if not after & own:
            raise LedgerError(refusal)
        stale = graph.stale_files(self.repo_root, sorted(after - own))
        if stale:
            raise LedgerError(
                f"node {node.get('id')!r} also anchors {', '.join(stale)}, which changed since "
                "its baseline and is not your file; a write would re-record that baseline too. "
                "Ask your Lead to update the node"
            )

    # -- Scoring --------------------------------------------------------------

    def score_record(
        self,
        caller: str,
        agent_id: str,
        file_id: int,
        ratings: list[dict],
        applicable: dict[str, str | None],
        kind: Literal["self", "lead"],
        targeted: list[str] | None = None,
    ) -> dict:
        if kind not in ("self", "lead"):
            raise LedgerError(f"unknown review kind {kind!r}")

        c = resolve(self.conn, caller, agent_id)
        file_row = self.conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
        if file_row is None:
            raise LedgerError(f"unknown file_id {file_id!r}")

        with ledger_errors():
            rating_objs = [rubric.parse_rating(r) for r in ratings]
        if not isinstance(applicable, dict):
            raise LedgerError(f"applicable must be an object. {rubric.schema_help()}")
        with ledger_errors():
            rubric.validate_ratings(rating_objs, applicable)

        handoff_row = self.conn.execute(
            "SELECT * FROM handoffs WHERE file_id = ? ORDER BY handoff_id DESC LIMIT 1",
            (file_id,),
        ).fetchone()

        if kind == "self":
            require_role(c, "coder")
            if file_row["owner_agent_id"] != c.name:
                raise LedgerError(f"{caller!r} does not own file {file_id!r}")
            subject_agent_id = c.agent_id
        else:
            require_role(c, "lead")
            subject_agent_id = self._lead_review_subject(c, caller, file_row, handoff_row)

        scores = rubric.dimension_scores(rating_objs)
        ok, reasons = rubric.passes(scores, rating_objs, self.settings.rubric)
        notes = json.dumps({"targeted": targeted}) if targeted else None

        with write_tx(self.conn) as conn:
            review_id, closed_ids, issue_ids = self._insert_review(
                conn,
                c,
                file_row,
                kind,
                handoff_id=handoff_row["handoff_id"]
                if kind == "lead" and handoff_row is not None
                else None,
                subject=subject_agent_id,
                ratings=rating_objs,
                applicable=applicable,
                outcome="pass" if ok else "fail",
                notes=notes,
            )

        return {
            "review_id": review_id,
            "kind": kind,
            "scores": scores,
            "ok": ok,
            "reasons": reasons,
            "issues": issue_ids,
            "closed_issues": closed_ids,
        }

    def _insert_review(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        file_row: sqlite3.Row,
        kind: str,
        *,
        handoff_id: int | None,
        subject: str | None,
        ratings: list[Rating],
        applicable: dict[str, str | None],
        outcome: str,
        notes: str | None,
    ) -> tuple[int | None, list[int], list[int | None]]:
        file_id = file_row["file_id"]
        cur = conn.execute(
            "INSERT INTO reviews (file_id, module_id, phase_id, reviewer_agent_id, "
            "subject_agent_id, kind, handoff_id, outcome, notes, applicable_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                file_row["module_id"],
                c.phase_id,
                c.agent_id,
                subject,
                kind,
                handoff_id,
                outcome,
                notes,
                json.dumps(applicable),
            ),
        )
        review_id = cur.lastrowid
        for rating in ratings:
            conn.execute(
                "INSERT INTO scores (review_id, dimension, criterion, value, reason) "
                "VALUES (?, ?, ?, ?, ?)",
                (review_id, rating.dimension, rating.criterion, rating.value, rating.reason),
            )
        closed: list[int] = []
        if kind != "self":
            reviewer = "the Lead" if kind == "lead" else "a fresh Coder's"
            closed = self._close_resolved_issues(conn, c.agent_id, file_id, ratings, reviewer)
        issues = [
            self._open_rating_issue(conn, c, file_id, rating)
            for rating in rubric.issues_from(ratings)
        ]
        return review_id, closed, issues

    def _lead_review_subject(
        self, c: Caller, caller: str, file_row: sqlite3.Row, handoff_row: sqlite3.Row | None
    ) -> str | None:
        if c.module_id != file_row["module_id"]:
            raise LedgerError(f"{caller!r} is not the Lead of this file's module")
        if handoff_row is None:
            raise LedgerError("no handoff exists for this file yet")
        if handoff_row["compared_at"] is not None:
            raise LedgerError(
                "review_compare already ran for this handoff; blind scoring is closed"
            )
        if latest_lead_review(self.conn, file_row["file_id"], handoff_row["handoff_id"]):
            raise LedgerError(
                "the Lead already scored this handoff; blind scoring allows one Lead score"
            )
        owner_row = self.conn.execute(
            "SELECT agent_id FROM agents WHERE name = ? AND run_id = ? "
            "ORDER BY started_at DESC LIMIT 1",
            (file_row["owner_agent_id"], c.run_id),
        ).fetchone()
        return owner_row["agent_id"] if owner_row is not None else None

    def _open_rating_issue(
        self, conn: sqlite3.Connection, c: Caller, file_id: int, rating: Rating
    ) -> int | None:
        existing = conn.execute(
            "SELECT issue_id FROM issues WHERE file_id = ? AND state = 'open' "
            "AND dimension = ? AND criterion = ?",
            (file_id, rating.dimension, rating.criterion),
        ).fetchone()
        if existing is not None:
            return existing["issue_id"]
        cur = conn.execute(
            "INSERT INTO issues (run_id, file_id, opened_by_agent_id, title, body, "
            "state, dimension, criterion) VALUES (?, ?, ?, ?, ?, 'open', ?, ?)",
            (
                c.run_id,
                file_id,
                c.agent_id,
                _criterion_text(rating.dimension, rating.criterion),
                rating.reason or "",
                rating.dimension,
                rating.criterion,
            ),
        )
        return cur.lastrowid

    def _close_resolved_issues(
        self,
        conn: sqlite3.Connection,
        closer: str,
        file_id: int,
        ratings: list[Rating],
        reviewer: str,
    ) -> list[int]:
        resolved = {
            (r.dimension, r.criterion) for r in ratings if r.value >= rubric.ISSUE_RESOLVED_AT
        }
        open_rows = conn.execute(
            "SELECT issue_id, dimension, criterion FROM issues "
            "WHERE file_id = ? AND state = 'open' AND dimension IS NOT NULL",
            (file_id,),
        ).fetchall()
        closed: list[int] = []
        for row in open_rows:
            if (row["dimension"], row["criterion"]) in resolved:
                conn.execute(
                    f"UPDATE issues SET state = 'closed', closed_by_agent_id = ?, "
                    f"resolution = ?, closed_at = {NOW} WHERE issue_id = ?",
                    (
                        closer,
                        f"rated {rubric.ISSUE_RESOLVED_AT} or higher in {reviewer} review",
                        row["issue_id"],
                    ),
                )
                closed.append(row["issue_id"])
        return closed

    def issue_close(self, caller: str, agent_id: str, issue_id: int, resolution: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            row = conn.execute("SELECT * FROM issues WHERE issue_id = ?", (issue_id,)).fetchone()
            if row is None:
                raise LedgerError(f"unknown issue_id {issue_id!r}")
            if row["state"] != "open":
                raise LedgerError(f"issue {issue_id} is already {row['state']}")
            if c.role == "lead":
                file_row = conn.execute(
                    "SELECT module_id FROM files WHERE file_id = ?", (row["file_id"],)
                ).fetchone()
                if file_row is None or file_row["module_id"] != c.module_id:
                    raise LedgerError(f"{caller!r} is not the Lead of this file's module")
            else:
                require_role(c, "oracle", "manager")
            conn.execute(
                f"UPDATE issues SET state = 'closed', closed_by_agent_id = ?, resolution = ?, "
                f"closed_at = {NOW} WHERE issue_id = ?",
                (c.agent_id, resolution, issue_id),
            )
        return row_dict(self.conn, "issues", "issue_id", issue_id)

    # -- Handoff ----------------------------------------------------------------

    def handoff_submit(
        self,
        caller: str,
        agent_id: str,
        file_id: int,
        open_issues: list[str],
        departures: list[str],
        review: dict | None = None,
    ) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "coder")
        file_row = self.conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
        if file_row is None:
            raise LedgerError(f"unknown file_id {file_id!r}")
        if file_row["owner_agent_id"] != c.name:
            raise LedgerError(f"{caller!r} does not own file {file_id!r}")
        self._block_handoff_for_open_cr(self.conn, file_id)
        self._require_brief_reread(c, file_id)
        pruned = self._drop_deleted_anchors(file_row)
        self._require_replaced_files_gone(file_row)
        verdict = self._check_review(c, file_row, review)
        test_run_id, self_review_id = self._require_handoff_evidence(
            caller, agent_id, file_row, verdict
        )
        if verdict is not None:
            self._require_no_fewer_tests(verdict["target"], test_run_id)
        result = verdict["result"] if verdict is not None else None
        if verdict is not None and result == CANNOT_FIX:
            open_issues = [f"cannot fix: {verdict['reason']}", *open_issues]

        records_dir = ledger_path(self.repo_root).parent
        path_version = versions.save_version(
            records_dir, file_id, agent_id, self.repo_root / file_row["path"]
        )
        test_version = (
            versions.save_version(
                records_dir, file_id, agent_id, self.repo_root / file_row["test_path"]
            )
            if file_row["test_path"]
            else None
        )
        product_versions = [
            (
                product["file_id"],
                versions.save_version(
                    records_dir, product["file_id"], agent_id, self.repo_root / product["path"]
                ),
            )
            for product in self._products(file_id)
        ]

        with write_tx(self.conn) as conn:
            version_id = _insert_version(conn, file_id, agent_id, path_version)
            test_version_id = (
                _insert_version(conn, file_id, agent_id, test_version)
                if test_version is not None
                else None
            )
            product_version_ids = [
                _insert_version(conn, product_id, agent_id, saved)
                for product_id, saved in product_versions
            ]
            cur = conn.execute(
                "INSERT INTO handoffs (file_id, agent_id, test_run_id, version_id, "
                "test_version_id, self_review_id, open_issues_json, departures_json, state, "
                "review_result, review_marks_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?)",
                (
                    file_id,
                    agent_id,
                    test_run_id,
                    version_id,
                    test_version_id,
                    self_review_id,
                    json.dumps(open_issues),
                    json.dumps(departures),
                    result,
                    json.dumps({"marks": verdict["marks"], "reason": verdict["reason"]})
                    if verdict is not None
                    else None,
                ),
            )
            handoff_id = cur.lastrowid
            superseded_ids, closed_departures = _supersede_handoffs(conn, file_id, handoff_id)
            _attach_departures(conn, c, file_id, handoff_id, departures)
            conn.execute("UPDATE files SET state = 'handed_up' WHERE file_id = ?", (file_id,))
            settle.sync_products(conn, file_id, "handed_up")
            review_id = None
            if verdict is not None and result == NO_CHANGE:
                review_id = self._record_no_change(conn, c, file_row, handoff_id, verdict)

            agent_row = conn.execute(
                "SELECT state FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            prior_state = agent_row["state"] if agent_row is not None else None
            conn.execute("UPDATE agents SET state = 'handed_up' WHERE agent_id = ?", (agent_id,))
            self._log_event(conn, agent_id, prior_state, "handed_up", "handoff_submit")
            wakeup = self._owe_wakeup(
                conn,
                c,
                c.parent_agent_id,
                "handoff_submit",
                self._handoff_pointer(conn, file_row, handoff_id, test_run_id, review_id, verdict),
                holdable=True,
            )

        handoff = row_dict(self.conn, "handoffs", "handoff_id", handoff_id)
        if review_id is not None:
            handoff["review_id"] = review_id
        if product_version_ids:
            handoff["product_version_ids"] = product_version_ids
        if path_version["deleted"]:
            handoff["deleted"] = True
        if pruned is not None:
            handoff["graph_pruned"] = pruned
        if superseded_ids:
            handoff["superseded_handoff_ids"] = superseded_ids
        if closed_departures:
            handoff["superseded_departures"] = closed_departures
            handoff["superseded_departures_note"] = (
                "These open departures were recorded on a handoff this one replaced, and are "
                "closed. Record each one that still applies with departure_record."
            )
        handoff["next"] = self.next_step(wakeup)
        return handoff

    def _drop_deleted_anchors(self, file_row: sqlite3.Row) -> dict[str, list[str]] | None:
        owned = [
            file_row["path"],
            file_row["test_path"],
            *(p["path"] for p in self._products(file_row["file_id"])),
        ]
        gone = [p for p in owned if p and not (self.repo_root / p).exists()]
        anchored = graph.anchored_paths(self.repo_root, gone)
        if not anchored:
            return None
        return graph.drop_anchors(self.repo_root, sorted(anchored))

    def _require_replaced_files_gone(self, file_row: sqlite3.Row) -> None:
        replaced = self._moved_paths(file_row["file_id"])
        left = [p for p in replaced if (self.repo_root / p).exists()]
        if left:
            raise LedgerError(
                "; ".join(f"{p} is the file this one replaces and still exists" for p in left)
                + f". Delete {'it' if len(left) == 1 else 'each'} with file_delete(path), then "
                "hand off again"
            )
        anchored = graph.nodes_on(self.repo_root, replaced)
        if anchored:
            detail = "; ".join(f"{p} (nodes {', '.join(ids)})" for p, ids in anchored.items())
            raise LedgerError(
                f"the code graph still anchors nodes on a file this one replaces: {detail}. "
                "Call graph_upsert for each node with anchors that leave the old path out and "
                f"name {file_row['path']}; a node that spans files keeps its other anchors"
            )

    def _check_review(self, c: Caller, file_row: sqlite3.Row, review: dict | None) -> dict | None:
        brief = active_review(self.conn, c.agent_id)
        if brief is None:
            if review is not None:
                raise LedgerError("only a Coder working a review brief passes review")
            return None
        if not isinstance(review, dict) or review.get("result") not in RESULTS:
            raise LedgerError(
                f"your brief is a review: pass review={{result, marks}} with result one of "
                f"{list(RESULTS)}; brief_get lists the requirements"
            )
        target = row_dict(self.conn, "handoffs", "handoff_id", brief["review_of_handoff_id"])
        _, requirements = requirements_of(self.conn, file_row["file_id"])
        marks = check_marks(review.get("marks"), len(requirements), self.repo_root)
        result = review["result"]
        unmet = [m["id"] for m in marks if not m["met"]]
        reason = str(review.get("reason") or "").strip()
        changed = changed_paths(self.conn, self.repo_root, file_row, target)
        if result == NO_CHANGE and unmet:
            raise LedgerError(f"requirement(s) {unmet} are not met; fix them, or report cannot fix")
        if result == NO_CHANGE and changed:
            raise LedgerError(f"{', '.join(changed)} changed, so the result is not 'no change'")
        if result == FIXED and not changed:
            raise LedgerError("nothing changed, so the result is not 'fixed'")
        if result == CANNOT_FIX and not (reason and unmet):
            raise LedgerError(
                "cannot fix needs a reason and at least one requirement marked not met"
            )
        self._require_tests_kept(file_row, target)
        scored = None
        if result == NO_CHANGE:
            scored = self._score_unchanged(file_row, review)
        elif review.get("ratings") is not None or review.get("applicable") is not None:
            raise LedgerError(
                "ratings and applicable go with 'no change' only; score a changed file with "
                "score_record(kind='self')"
            )
        return {
            "result": result,
            "marks": marks,
            "reason": reason or None,
            "changed": changed,
            "target": target,
            "scored": scored,
        }

    def _score_unchanged(self, file_row: sqlite3.Row, review: dict) -> dict:
        ratings, applicable = review.get("ratings"), review.get("applicable")
        if not isinstance(ratings, list) or not isinstance(applicable, dict):
            raise LedgerError(
                f"'no change' needs your own ratings and applicable. {rubric.schema_help()}"
            )
        with ledger_errors():
            parsed = [rubric.parse_rating(r) for r in ratings]
            rubric.validate_ratings(parsed, applicable)
        scores = rubric.dimension_scores(parsed)
        try:
            self._floor_pass_dimensions(file_row["file_id"], scores, parsed)
        except LedgerError as exc:
            reasons = str(exc).partition(": ")[2]
            raise LedgerError(
                f"your scores do not pass ({reasons}); fix the file, or report cannot fix"
            ) from exc
        return {"ratings": parsed, "applicable": applicable, "scores": scores}

    def _record_no_change(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        file_row: sqlite3.Row,
        handoff_id: int | None,
        verdict: dict,
    ) -> int | None:
        target, scored = verdict["target"], verdict["scored"]
        ok, _ = rubric.passes(scored["scores"], scored["ratings"], self.settings.rubric)
        review_id, _, _ = self._insert_review(
            conn,
            c,
            file_row,
            "review",
            handoff_id=handoff_id,
            subject=target["agent_id"],
            ratings=scored["ratings"],
            applicable=scored["applicable"],
            outcome="pass" if ok else "fail",
            notes=None,
        )
        conn.execute(f"UPDATE handoffs SET compared_at = {NOW} WHERE handoff_id = ?", (handoff_id,))
        return review_id

    def _require_tests_kept(self, file_row: sqlite3.Row, target: dict) -> None:
        path = file_row["test_path"]
        if not path or target["test_version_id"] is None:
            return
        row = self.conn.execute(
            "SELECT content FROM versions WHERE version_id = ?", (target["test_version_id"],)
        ).fetchone()
        current = self.repo_root / path
        why = weakened_test(
            path,
            bytes(row["content"]).decode("utf-8", errors="replace"),
            current.read_text(encoding="utf-8", errors="replace") if current.is_file() else "",
        )
        if why is not None:
            raise LedgerError(
                f"this review removes or weakens a test: {why}. Restore it and only add tests; "
                "when the old test is wrong, report cannot fix"
            )

    def _require_no_fewer_tests(self, target: dict, test_run_id: int | None) -> None:
        before, after = (
            row_dict(self.conn, "test_runs", "test_run_id", run_id)
            for run_id in (target["test_run_id"], test_run_id)
        )
        if after["passed"] < before["passed"] or after["skipped"] > before["skipped"]:
            raise LedgerError(
                f"this review removes or weakens a test: run {test_run_id} passed "
                f"{after['passed']} and skipped {after['skipped']}, against {before['passed']} "
                f"and {before['skipped']} before the review"
            )

    def _handoff_pointer(
        self,
        conn: sqlite3.Connection,
        file_row: sqlite3.Row,
        handoff_id: int | None,
        test_run_id: int | None,
        review_id: int | None,
        verdict: dict | None,
    ) -> str:
        path, file_id = file_row["path"], file_row["file_id"]
        waiting = f"Handoff {handoff_id} for {path} is waiting in the ledger."
        if verdict is None:
            if self.settings.review != "coder" or test_run_id is None:
                return waiting
            return (
                f"{waiting} Review mode is coder: do not score it. Decide its departures, then "
                f"brief_create(kind='review', file_id={file_id}, body='') for a new Coder name "
                "and agent_spawn it."
            )
        result = verdict["result"]
        head = (
            f"Review of {path}: {result}; handoff {handoff_id}, test run {test_run_id}"
            + (f", review {review_id}" if review_id is not None else "")
            + "."
        )
        if result == NO_CHANGE:
            return f"{head} Approve or return it; do not read the diff."
        steps = (
            f"Read handoff_diff({handoff_id}), score_record(kind='lead'), review_compare"
            if verdict["changed"]
            else "score_record(kind='lead') and review_compare"
        )
        if result == FIXED:
            return f"{head} {steps}, then decide."
        return f"{head} Reason: {verdict['reason'][:300]} {steps}, then return or accept it."

    def _require_handoff_evidence(
        self, caller: str, agent_id: str, file_row: sqlite3.Row, verdict: dict | None = None
    ) -> tuple[int | None, int | None]:
        test_run_id = None
        deleted = not (self.repo_root / file_row["path"]).exists()
        test_path = file_row["test_path"]
        if test_path and not (deleted and not (self.repo_root / test_path).exists()):
            test_result = self.tests_run(caller, agent_id, "file", test_path)
            if test_result["state"] == "running":
                raise LedgerError(
                    f"test run {test_result['test_run_id']} of {test_path} is still "
                    "running. End your turn; its wake-up names the result, and handoff_submit "
                    "then uses it"
                )
            if not test_result["ok"]:
                raise LedgerError(f"tests are not passing: {test_result['reason']}")
            test_run_id = test_result["test_run_id"]

        if not deleted:
            graph_ok, graph_reasons = graph.graph_current_for(self.repo_root, file_row["path"])
            if not graph_ok:
                raise LedgerError(
                    f"code graph is not current for {file_row['path']}: {'; '.join(graph_reasons)}"
                )
        paths = [p for p in (file_row["path"], file_row["test_path"]) if p]
        stale = graph.stale_files(self.repo_root, paths)
        if stale:
            detail = "; ".join(f"{p} (nodes {', '.join(ids)})" for p, ids in stale.items())
            raise LedgerError(
                f"code graph is stale: changed since its baseline: {detail}. Re-read each node "
                "against its file, then call graph_upsert for it again; the call records the "
                "file's current content as the baseline. A node that spans files is your "
                "Lead's to update"
            )

        if verdict is not None and not verdict["changed"]:
            return test_run_id, verdict["target"]["self_review_id"]
        self_review = self.conn.execute(
            "SELECT * FROM reviews WHERE file_id = ? AND kind = 'self' "
            "AND (? IS NULL OR reviewer_agent_id = ?) ORDER BY review_id DESC LIMIT 1",
            (file_row["file_id"], verdict and agent_id, agent_id),
        ).fetchone()
        stale_since = file_row["stale_since"]
        if self_review is None or (
            stale_since is not None and self_review["created_at"] <= stale_since
        ):
            raise LedgerError("self review is missing or older than the last edit")
        return test_run_id, self_review["review_id"]

    def _require_brief_reread(self, c: Caller, file_id: int) -> None:
        returned = self.conn.execute(
            "SELECT MAX(decided_at) AS at FROM handoffs WHERE file_id = ? AND state = 'returned'",
            (file_id,),
        ).fetchone()["at"]
        if returned is None:
            return
        brief = self.conn.execute(
            "SELECT last_read_by_child_at FROM briefs WHERE child_name = ? "
            "ORDER BY created_at DESC, brief_id DESC LIMIT 1",
            (c.name,),
        ).fetchone()
        read_at = brief["last_read_by_child_at"] if brief is not None else None
        if read_at is None or read_at < returned:
            raise LedgerError(
                f"re-read your brief before this handoff: call brief_get(caller_name={c.name!r}, "
                f"child_name={c.name!r}). The work came back at {returned}, and the brief, not "
                "your memory of it, is the task"
            )

    def _products(self, file_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM files WHERE source_file_id = ? AND released_at IS NULL ORDER BY file_id",
            (file_id,),
        ).fetchall()

    def file_delete(self, caller: str, agent_id: str, path: str) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "coder")
        file_row = self.conn.execute(
            "SELECT * FROM files WHERE file_id = ? AND released_at IS NULL", (c.file_id,)
        ).fetchone()
        owned = (
            {
                file_row["path"],
                file_row["test_path"],
                *(p["path"] for p in self._products(file_row["file_id"])),
                *self._moved_paths(file_row["file_id"]),
            }
            if file_row is not None
            else set()
        )
        if path not in owned:
            raise LedgerError(
                f"{caller!r} may delete only its own claimed file, test file, or products, "
                f"not {path!r}"
            )
        target = self.repo_root / path
        if not target.resolve().is_relative_to(self.repo_root.resolve()):
            raise LedgerError(f"{path!r} is outside the repo, so file_delete leaves it")
        if not target.is_file():
            raise LedgerError(f"{path!r} is not a file on disk")
        target.unlink()
        assert file_row is not None
        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE files SET stale_since = {NOW} WHERE file_id = ?", (file_row["file_id"],)
            )
            row = conn.execute(
                "SELECT state FROM agents WHERE agent_id = ?", (c.agent_id,)
            ).fetchone()
            state = row["state"] if row is not None else None
            self._log_event(conn, c.agent_id, state, state or "working", f"file_delete: {path}")
        return {
            "file_id": file_row["file_id"],
            "path": path,
            "deleted": True,
            "next": (
                "handoff_submit records the deletion as the file's version, and the Lead "
                "reviews it like an edit. Score the file with score_record(kind='self') first."
            ),
        }

    # -- Review -----------------------------------------------------------------

    def review_compare(self, caller: str, agent_id: str, handoff_id: int) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "lead")
        handoff_row, file_row = self._lead_handoff(c, handoff_id)

        lead_review = latest_lead_review(self.conn, file_row["file_id"], handoff_row["handoff_id"])
        if lead_review is None:
            raise LedgerError("no lead review exists for this handoff yet")

        self_scores = (
            self._scores_for(handoff_row["self_review_id"])
            if handoff_row["self_review_id"] is not None
            else {}
        )
        lead_scores = self._scores_for(lead_review["review_id"])
        disagreements = rubric.disagreements(self_scores, lead_scores, self.settings.rubric)

        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE handoffs SET compared_at = {NOW} WHERE handoff_id = ?", (handoff_id,)
            )

        return {
            "handoff_id": handoff_id,
            "self_scores": self_scores,
            "lead_scores": lead_scores,
            "disagreements": disagreements,
        }

    def _tests_owed(self, module_id: int) -> dict:
        if settle.unsettled_files(self.conn, self.repo_root, module_id):
            return {}
        owed = self.uncovered_module_tests(module_id)
        return {} if owed is None else {"tests_owed": owed}

    def handoff_diff(self, caller: str, agent_id: str, handoff_id: int) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "lead", "manager")
        if c.role == "lead":
            handoff_row, file_row = self._lead_handoff(c, handoff_id)
        else:
            handoff_row = self.conn.execute(
                "SELECT h.* FROM handoffs h JOIN files f ON f.file_id = h.file_id "
                "JOIN modules m ON m.module_id = f.module_id "
                "WHERE h.handoff_id = ? AND m.phase_id = ?",
                (handoff_id, c.phase_id),
            ).fetchone()
            if handoff_row is None:
                raise LedgerError(f"no handoff {handoff_id} in your phase")
            file_row = self.conn.execute(
                "SELECT * FROM files WHERE file_id = ?", (handoff_row["file_id"],)
            ).fetchone()
        before = self.conn.execute(
            "SELECT version_id, test_version_id FROM handoffs "
            "WHERE file_id = ? AND handoff_id < ? ORDER BY handoff_id DESC LIMIT 1",
            (file_row["file_id"], handoff_id),
        ).fetchone()
        diff = "".join(
            self._version_diff(
                path,
                handoff_row[column],
                before[column] if before is not None else None,
            )
            for column, path in (
                ("version_id", file_row["path"]),
                ("test_version_id", file_row["test_path"]),
            )
            if path and handoff_row[column] is not None
        )
        result = {"handoff_id": handoff_id, "path": file_row["path"], "diff": diff[:DIFF_CHARS]}
        if len(diff) > DIFF_CHARS:
            result["truncated"] = True
        if handoff_row["test_run_id"] is not None:
            result["test_run"] = self._run_facts(self.conn, handoff_row["test_run_id"])
        if handoff_row["review_result"] is not None:
            result["review"] = {"result": handoff_row["review_result"]} | json.loads(
                handoff_row["review_marks_json"]
            )
        return result

    def _version_diff(self, path: str, version_id: int, before_id: int | None) -> str:
        def content(wanted: int) -> str:
            row = self.conn.execute(
                "SELECT content FROM versions WHERE version_id = ?", (wanted,)
            ).fetchone()
            return bytes(row["content"]).decode("utf-8", errors="replace")

        old = head_content(self.repo_root, path) if before_id is None else content(before_id)
        lines = difflib.unified_diff(
            old.splitlines(), content(version_id).splitlines(), path, path, lineterm=""
        )
        return "".join(f"{line}\n" for line in lines)

    def approve(
        self, caller: str, agent_id: str, handoff_id: int, notes: str | None = None
    ) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "lead")
        handoff_row, file_row = self._lead_handoff(c, handoff_id, decision=True)
        if handoff_row["review_result"] == CANNOT_FIX:
            raise LedgerError(
                f"the review of handoff {handoff_id} is 'cannot fix', so a requirement is not "
                "met: return_work or accept_incomplete it"
            )
        if handoff_row["compared_at"] is None:
            raise LedgerError("review_compare has not run for this handoff")

        lead_review = latest_lead_review(self.conn, file_row["file_id"], handoff_row["handoff_id"])
        if lead_review is None:
            raise LedgerError("no lead review exists for this handoff")
        lead_scores = self._scores_for(lead_review["review_id"])
        floor_dimensions = self._floor_pass_dimensions(
            file_row["file_id"], lead_scores, self._ratings_for(lead_review["review_id"])
        )
        t = self.settings.rubric

        open_issue = self.conn.execute(
            "SELECT 1 FROM issues WHERE file_id = ? AND state = 'open' LIMIT 1",
            (file_row["file_id"],),
        ).fetchone()
        if open_issue is not None:
            raise LedgerError("the file has an open issue")
        self._block_approve_for_cr(self.conn, file_row["file_id"])
        self._block_approve_for_departures(self.conn, handoff_id)
        if _regressed(self.conn, handoff_id):
            raise LedgerError(
                f"handoff {handoff_id} was classified a regression, and the file was restored "
                "to the kept version; the Coder submits the fix again"
            )
        # attempt_record classifies against two Lead reviews, so only a file with two can be
        # classified; a fix returned without a score would otherwise block approval for good.
        lead_reviews = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM reviews WHERE file_id = ? AND {_GATE_REVIEW}",
            (file_row["file_id"],),
        ).fetchone()["n"]
        latest_attempt = self.conn.execute(
            "SELECT classified_handoff_id FROM attempts WHERE file_id = ? "
            "ORDER BY attempt_id DESC LIMIT 1",
            (file_row["file_id"],),
        ).fetchone()
        if (
            lead_reviews >= 2
            and latest_attempt is not None
            and latest_attempt["classified_handoff_id"] != handoff_id
        ):
            raise LedgerError(
                f"the fix in handoff {handoff_id} is not classified; call attempt_record for "
                "it before approve"
            )
        self._require_handoff_unchanged(handoff_row, file_row)

        with self._release_tx() as conn:
            conn.execute(
                f"UPDATE handoffs SET state = 'approved', decided_notes = ?, "
                f"decided_at = {NOW}, decided_by = ?, floor_pass_json = ? WHERE handoff_id = ?",
                (
                    notes,
                    c.agent_id,
                    json.dumps(floor_dimensions) if floor_dimensions else None,
                    handoff_id,
                ),
            )
            conn.execute(
                f"UPDATE files SET state = 'approved', released_at = {NOW} WHERE file_id = ?",
                (file_row["file_id"],),
            )
            settle.sync_products(conn, file_row["file_id"], "approved", released="set")
            for dimension in floor_dimensions:
                conn.execute(
                    "INSERT INTO departures (run_id, agent_id, file_id, kind, state, body) "
                    "VALUES (?, ?, ?, 'shortfall', 'recorded', ?)",
                    (
                        c.run_id,
                        c.agent_id,
                        file_row["file_id"],
                        f"Floor pass: {dimension} scored {lead_scores[dimension]} (target "
                        f"{t.target}, floor {t.floor}) after the file's last escalation round.",
                    ),
                )
            self._mark_departures_reworked(conn, file_row["file_id"], handoff_id)
            self._release_agent(conn, handoff_row["agent_id"], "approve")
            woken = self._wake_file_waiters(conn, c, file_row["path"], "approved")
            if not settle.unsettled_files(conn, self.repo_root, file_row["module_id"]):
                conn.execute(
                    "UPDATE modules SET state = 'approved' WHERE module_id = ?",
                    (file_row["module_id"],),
                )

        result = row_dict(self.conn, "handoffs", "handoff_id", handoff_id)
        result |= self._tests_owed(file_row["module_id"])
        if floor_dimensions:
            result["floor_pass_dimensions"] = floor_dimensions
        if woken:
            result["woken_waiters"] = [
                {"name": w["to_name"], "next": self.next_step(w)} for w in woken
            ]
        return result

    def _require_handoff_unchanged(self, handoff_row: sqlite3.Row, file_row: sqlite3.Row) -> None:
        for label, version_id, rel in (
            ("file", handoff_row["version_id"], file_row["path"]),
            ("test file", handoff_row["test_version_id"], file_row["test_path"]),
        ):
            if version_id is None or not rel:
                continue
            stored = self.conn.execute(
                "SELECT sha256 FROM versions WHERE version_id = ?", (version_id,)
            ).fetchone()
            if stored is None or stored["sha256"] != versions.sha256_of(self.repo_root / rel):
                raise LedgerError(
                    f"the {label} {rel} changed after handoff {handoff_row['handoff_id']}; "
                    "the Lead returns this handoff with return_work, and the Coder submits again"
                )

    def _floor_pass_dimensions(
        self, file_id: int, lead_scores: dict[str, float], ratings: list[Rating]
    ) -> list[str]:
        t = self.settings.rubric
        ok, reasons = rubric.passes(lead_scores, ratings, t)
        if ok:
            return []
        at_or_above_floor = all(score >= t.floor for score in lead_scores.values())
        no_criterion_below_floor = all(r.value >= t.criterion_floor for r in ratings)
        if at_or_above_floor and no_criterion_below_floor and self._file_at_last_round(file_id):
            return sorted(d for d, score in lead_scores.items() if score < t.target)
        raise LedgerError(f"the lead review does not pass: {'; '.join(reasons)}")

    def return_work(
        self, caller: str, agent_id: str, handoff_id: int, issues: list[str], targeted: list[str]
    ) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "lead")
        handoff_row, file_row = self._lead_handoff(c, handoff_id, decision=True)

        self._block_return_for_open_departures(self.conn, handoff_id)

        next_round = self.conn.execute(
            "SELECT COALESCE(MAX(round), 0) + 1 AS n FROM attempts WHERE file_id = ?",
            (file_row["file_id"],),
        ).fetchone()["n"]

        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE handoffs SET state = 'returned', decided_at = {NOW}, decided_by = ? "
                "WHERE handoff_id = ?",
                (c.agent_id, handoff_id),
            )
            conn.execute(
                "UPDATE files SET state = 'returned' WHERE file_id = ?", (file_row["file_id"],)
            )
            settle.sync_products(conn, file_row["file_id"], "returned")
            coder_row = conn.execute(
                "SELECT state, state_before_park FROM agents WHERE agent_id = ?",
                (handoff_row["agent_id"],),
            ).fetchone()
            # 'idle', not 'working': the Coder's turn ended at its handoff, and the Stop
            # hook reads 'working' as a turn in progress. Its next tool use marks it working.
            if coder_row is not None:
                column = "state_before_park" if coder_row["state"] == "parked" else "state"
                conn.execute(
                    f"UPDATE agents SET {column} = 'idle' WHERE agent_id = ?",
                    (handoff_row["agent_id"],),
                )
                self._log_event(
                    conn, handoff_row["agent_id"], logical_state(coder_row), "idle", "return_work"
                )
            cur = conn.execute(
                "INSERT INTO attempts (file_id, handoff_id, issue_ids_json, targeted_json, "
                "round) VALUES (?, ?, ?, ?, ?)",
                (
                    file_row["file_id"],
                    handoff_id,
                    json.dumps(issues),
                    json.dumps(targeted),
                    next_round,
                ),
            )
            attempt_id = cur.lastrowid
            coder_name = conn.execute(
                "SELECT name FROM agents WHERE agent_id = ?", (handoff_row["agent_id"],)
            ).fetchone()
            pointer = f"Handoff {handoff_id} for {file_row['path']} is returned"
            if coder_name is not None:
                body = "\n".join(
                    [
                        f"{pointer} (fix round {next_round}).",
                        "Issues:",
                        *(f"- {issue}" for issue in issues),
                        f"Dimensions to move: {', '.join(targeted) or 'none named'}",
                    ]
                )
                conn.execute(
                    "INSERT INTO messages (run_id, from_name, to_name, body) VALUES (?, ?, ?, ?)",
                    (c.run_id, c.name, coder_name["name"], body),
                )
            wakeup = self._owe_wakeup(
                conn,
                c,
                handoff_row["agent_id"],
                "return_work",
                f"{pointer}; read its issues with message_inbox and fix them.",
            )

        attempt = row_dict(self.conn, "attempts", "attempt_id", attempt_id)
        attempt["next"] = self.next_step(wakeup)
        return attempt

    def _round_advance_target(
        self, conn: sqlite3.Connection, issue: dict, next_round: int
    ) -> sqlite3.Row | None:
        issue_row = conn.execute(
            "SELECT * FROM issues WHERE issue_id = ?", (issue["issue_id"],)
        ).fetchone()
        if issue_row is None:
            return None
        chain = self._issue_chain(conn, issue_row)
        if not chain:
            return None
        return escalation_target(chain, next_round)

    def attempt_record(self, caller: str, agent_id: str, file_id: int) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "lead")
        file_row = self._lead_file(c, file_id)

        last_attempt = self.conn.execute(
            "SELECT * FROM attempts WHERE file_id = ? ORDER BY attempt_id DESC LIMIT 1",
            (file_id,),
        ).fetchone()
        if last_attempt is None:
            raise LedgerError("no attempt is pending for this file")
        handoff = self.conn.execute(
            "SELECT * FROM handoffs WHERE file_id = ? ORDER BY handoff_id DESC LIMIT 1",
            (file_id,),
        ).fetchone()
        if handoff is None:
            raise LedgerError("no handoff exists for this file yet")
        handoff_id = handoff["handoff_id"]
        returned_id = last_attempt["handoff_id"]
        if returned_id is not None and handoff_id <= returned_id:
            raise LedgerError(
                f"no handoff has replaced the returned handoff {returned_id}; wait for the "
                "Coder's fix, score it, then call attempt_record"
            )
        after_review = latest_lead_review(self.conn, file_id, handoff_id)
        if after_review is None:
            raise LedgerError(
                f"handoff {handoff_id} has no Lead score; call score_record(kind='lead'), "
                "then attempt_record"
            )
        previous = last_attempt["outcome"]
        if previous is not None and (
            last_attempt["classified_handoff_id"] == handoff_id or _regressed(self.conn, handoff_id)
        ):
            raise LedgerError(
                f"the latest attempt on file {file_id} is already classified ({previous}); "
                "return the work again, or score the Coder's next handoff"
            )
        # The new review is compared with the latest review of the kept version, so a review
        # that a regression discarded is never the baseline.
        same_content = self._same_content_handoffs(handoff)
        before_review = self.conn.execute(
            f"SELECT * FROM reviews WHERE file_id = ? AND {_GATE_REVIEW} AND review_id < ? "
            "AND details_json IS NOT ? AND (handoff_id IS NULL "
            f"OR handoff_id NOT IN ({in_clause(same_content)})) ORDER BY review_id DESC LIMIT 1",
            (file_id, after_review["review_id"], _REGRESSED_REVIEW, *same_content),
        ).fetchone()
        if before_review is None:
            raise LedgerError("need two lead reviews to classify an attempt")
        after_scores = self._scores_for(after_review["review_id"])
        before_scores = self._scores_for(before_review["review_id"])

        targeted = set(json.loads(last_attempt["targeted_json"] or "[]"))

        outcome = rubric.classify(before_scores, after_scores, targeted, self.settings.rubric)

        open_issues = dict_rows(
            self.conn.execute(
                "SELECT * FROM issues WHERE file_id = ? AND state = 'open'", (file_id,)
            )
        )
        restore_from = (
            self._regression_restore_point(file_id, same_content)
            if outcome == "regression"
            else None
        )

        kept_review = before_review if outcome == "regression" else after_review
        kept_scores = before_scores if outcome == "regression" else after_scores
        kept_ratings = self._ratings_for(kept_review["review_id"])

        # A replacement handoff reclassifies the same attempt, which counts against the
        # escalation budget once.
        recorded = outcome if previous is None or outcome == "regression" else previous
        charged = previous is None or (previous == "improved" and recorded == "regression")

        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE attempts SET outcome = ?, classified_handoff_id = ? WHERE attempt_id = ?",
                (recorded, handoff_id, last_attempt["attempt_id"]),
            )
            if outcome == "regression":
                # Mark what the regression discarded, so the next attempt compares with the
                # kept version and a later regression does not restore this one.
                conn.execute(
                    "UPDATE reviews SET details_json = ?, handoff_id = ? WHERE review_id = ?",
                    (_REGRESSED_REVIEW, handoff_id, after_review["review_id"]),
                )
                conn.execute(
                    f"UPDATE reviews SET details_json = ? WHERE file_id = ? AND {_GATE_REVIEW} "
                    f"AND handoff_id IN ({in_clause(same_content)})",
                    (_REGRESSED_REVIEW, file_id, *same_content),
                )
                conn.execute(
                    "UPDATE handoffs SET decided_notes = ? "
                    f"WHERE handoff_id IN ({in_clause(same_content)})",
                    (_REGRESSED_HANDOFF, *same_content),
                )
            rounds, escalated, notices = self._advance_issue_rounds(
                conn, c, file_row, open_issues, outcome, kept_scores, kept_ratings, charged
            )
            if restore_from is not None:
                self._restore_handoff(conn, file_row, restore_from)

        return {
            "outcome": outcome,
            "rounds": rounds,
            "escalated": escalated,
            "notifications": notices,
        }

    def _same_content_handoffs(self, handoff: sqlite3.Row) -> list[int]:
        # A no-change review hands off the content it reviewed, so both go together.
        ids = [handoff["handoff_id"]]
        while handoff["review_result"] == NO_CHANGE:
            handoff = self.conn.execute(
                "SELECT h.* FROM briefs b JOIN handoffs h "
                "ON h.handoff_id = b.review_of_handoff_id "
                "WHERE b.acked_by_agent_id = ? AND b.file_id = ?",
                (handoff["agent_id"], handoff["file_id"]),
            ).fetchone()
            ids.append(handoff["handoff_id"])
        return ids

    def _regression_restore_point(self, file_id: int, discarded: list[int]) -> sqlite3.Row:
        # The one to restore is the latest earlier handoff that an earlier regression did not
        # discard. `discarded` holds every handoff with the regressing content.
        handoff = self.conn.execute(
            f"SELECT * FROM handoffs h WHERE h.file_id = ? AND NOT {_IS_REGRESSED} "
            f"AND h.handoff_id NOT IN ({in_clause(discarded)}) "
            "ORDER BY h.handoff_id DESC LIMIT 1",
            (file_id, _REGRESSED_HANDOFF, _REGRESSED_REVIEW, *discarded),
        ).fetchone()
        if handoff is None:
            raise LedgerError("no earlier handoff to restore for a regression")
        return handoff

    def _advance_issue_rounds(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        file_row: sqlite3.Row,
        open_issues: list[dict],
        outcome: str,
        kept_scores: dict[str, float],
        kept_ratings: list[Rating],
        charged: bool,
    ) -> tuple[dict[int, int], list[dict], list[dict]]:
        escalation = self.settings.escalation
        rounds: dict[int, int] = {}
        escalated: list[dict] = []
        notices: list[dict] = []
        for issue in open_issues:
            if not charged or outcome not in ("plateau", "regression"):
                rounds[issue["issue_id"]] = issue["round"]
                continue
            new_attempts = issue["attempts"] + 1
            next_round = issue["round"] + 1
            if new_attempts >= escalation.attempts_per_round and next_round <= escalation.rounds:
                moved = self._escalate_issue(conn, c, file_row["path"], issue, next_round)
                rounds[issue["issue_id"]] = next_round
                if moved is not None:
                    escalated.append(moved)
                continue
            conn.execute(
                "UPDATE issues SET attempts = ? WHERE issue_id = ?",
                (new_attempts, issue["issue_id"]),
            )
            rounds[issue["issue_id"]] = issue["round"]
            if (
                issue["round"] >= escalation.rounds
                and new_attempts >= escalation.attempts_per_round
            ):
                notice = self._notify_last_round_below_floor(
                    conn, issue, file_row["path"], kept_scores, kept_ratings
                )
                if notice is not None:
                    notices.append(notice)
        return rounds, escalated, notices

    def _escalate_issue(
        self, conn: sqlite3.Connection, c: Caller, path: str, issue: dict, next_round: int
    ) -> dict | None:
        target = self._round_advance_target(conn, issue, next_round)
        conn.execute(
            "UPDATE issues SET round = ?, attempts = 0, escalated_to = ? WHERE issue_id = ?",
            (next_round, target["name"] if target is not None else None, issue["issue_id"]),
        )
        if target is None:
            return None
        pointer = (
            f"Issue {issue['issue_id']} for {path} moved to round "
            f"{next_round}; read it with issue_list."
        )
        conn.execute(
            "INSERT INTO messages (run_id, from_name, to_name, body) VALUES (?, ?, ?, ?)",
            (c.run_id, c.name, target["name"], pointer),
        )
        wakeup = self._owe_wakeup(conn, c, target["agent_id"], "attempt_record", pointer)
        return {
            "issue_id": issue["issue_id"],
            "round": next_round,
            "escalated_to": target["name"],
            "next": self.next_step(wakeup),
        }

    def _restore_handoff(
        self, conn: sqlite3.Connection, file_row: sqlite3.Row, restore_from: sqlite3.Row
    ) -> None:
        self._restore_stored_version(
            conn, restore_from["version_id"], self.repo_root / file_row["path"]
        )
        if file_row["test_path"]:
            self._restore_stored_version(
                conn, restore_from["test_version_id"], self.repo_root / file_row["test_path"]
            )
        if restore_from["agent_id"] is not None:
            self._log_event(
                conn,
                restore_from["agent_id"],
                None,
                "restored",
                f"attempt_record: regression restored version_id={restore_from['version_id']}",
            )

    def _restore_stored_version(
        self, conn: sqlite3.Connection, version_id: int | None, target: Path
    ) -> None:
        row = conn.execute("SELECT * FROM versions WHERE version_id = ?", (version_id,)).fetchone()
        if row is not None and row["stored_path"]:
            versions.restore_version(ledger_path(self.repo_root).parent, row["stored_path"], target)

    def _notify_last_round_below_floor(
        self,
        conn: sqlite3.Connection,
        issue: dict,
        path: str,
        scores: dict[str, float],
        ratings: list[Rating],
    ) -> dict | None:
        t = self.settings.rubric
        dimension, criterion = issue["dimension"], issue["criterion"]
        if dimension is not None:
            low_scores = (
                {dimension: scores[dimension]} if scores.get(dimension, 100) < t.floor else {}
            )
            low_ratings = [
                r
                for r in ratings
                if r.dimension == dimension
                and (criterion is None or r.criterion == criterion)
                and r.value < t.criterion_floor
            ]
        else:
            low_scores = {d: s for d, s in scores.items() if s < t.floor}
            low_ratings = [r for r in ratings if r.value < t.criterion_floor]
        if not low_scores and not low_ratings:
            return None
        below = [f"{d} {s:g} (floor {t.floor})" for d, s in sorted(low_scores.items())] + [
            f"{r.dimension}.{r.criterion} {r.value} (floor {t.criterion_floor})"
            for r in low_ratings
        ]
        return notify.record(
            conn,
            issue["run_id"],
            kind="error",
            event_key=f"issue:{issue['issue_id']}",
            message=(
                f"Issue {issue['issue_id']} on {path} ended round {issue['round']} below the "
                f"floor: {issue['title']}; {', '.join(below)}"
            ),
            channels=self.settings.channels_for("rubric_floor"),
        )

    def accept_incomplete(self, caller: str, agent_id: str, handoff_id: int, reason: str) -> dict:
        if not reason.strip():
            raise LedgerError("accept_incomplete needs a reason: why the work stops short")
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "lead")
        handoff_row, file_row = self._lead_handoff(c, handoff_id, decision=True)
        if handoff_row["compared_at"] is None:
            raise LedgerError(
                "review_compare has not run for this handoff; score it blind with "
                "score_record(kind='lead') and compare before you accept less"
            )
        open_issues = json.loads(handoff_row["open_issues_json"] or "[]")
        issue_ids = [
            row["issue_id"]
            for row in self.conn.execute(
                "SELECT issue_id FROM issues WHERE file_id = ? AND state = 'open' "
                "ORDER BY issue_id",
                (file_row["file_id"],),
            )
        ]
        if not open_issues and not issue_ids:
            raise LedgerError(
                "nobody reported this work as incomplete: the handoff lists no open issue and "
                "the file has no open issue. Return the work, or approve it"
            )
        self._block_approve_for_departures(self.conn, handoff_id)

        with self._release_tx() as conn:
            conn.execute(
                f"UPDATE handoffs SET state = 'incomplete', decided_notes = ?, "
                f"decided_at = {NOW}, decided_by = ? WHERE handoff_id = ?",
                (reason, c.agent_id, handoff_id),
            )
            conn.execute(
                f"UPDATE files SET state = 'incomplete', released_at = {NOW} WHERE file_id = ?",
                (file_row["file_id"],),
            )
            settle.sync_products(conn, file_row["file_id"], "incomplete", released="set")
            self._mark_departures_reworked(conn, file_row["file_id"], handoff_id)
            self._release_agent(conn, handoff_row["agent_id"], "accept_incomplete")
            woken = self._wake_file_waiters(conn, c, file_row["path"], "incomplete")

            cur = conn.execute(
                "INSERT INTO deferrals (run_id, file_id, proposed_by, reason, kind, state, "
                "open_issues_json, issue_ids_json) VALUES (?, ?, ?, ?, 'file', 'open', ?, ?)",
                (
                    c.run_id,
                    file_row["file_id"],
                    c.agent_id,
                    reason,
                    json.dumps(open_issues),
                    json.dumps(issue_ids),
                ),
            )
            deferral_id = cur.lastrowid

        result = row_dict(self.conn, "deferrals", "deferral_id", deferral_id)
        result |= self._tests_owed(file_row["module_id"])
        if woken:
            result["woken_waiters"] = [
                {"name": w["to_name"], "next": self.next_step(w)} for w in woken
            ]
        return result

    # -- Agreements ---------------------------------------------------------------

    def deferral_propose(
        self,
        caller: str,
        agent_id: str,
        body: str,
        file_id: int | None = None,
        *,
        kind: str,
        parties: list[str] | None = None,
    ) -> dict:
        if kind not in DEFERRAL_KINDS:
            raise LedgerError(
                f"unknown deferral kind {kind!r}; use one of {list(DEFERRAL_KINDS)}: file "
                "(a file's task or tests), module (a module's scope or a contract between its "
                "files), cross_module (that, when another module is affected), phase (a phase's "
                "scope or a contract between modules), plan (the phase plan, or work moved to a "
                "later phase), prd (what the PRD asks for)"
            )
        parties = parties or []
        wakeup = None
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            arbiter = self._arbiter(conn, c, parties) if parties else None
            cur = conn.execute(
                "INSERT INTO deferrals (run_id, file_id, proposed_by, reason, kind, parties_json, "
                "arbiter_agent_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, 'open')",
                (
                    c.run_id,
                    file_id,
                    c.agent_id,
                    body,
                    kind,
                    json.dumps(parties) if parties else None,
                    arbiter["agent_id"] if arbiter is not None else None,
                ),
            )
            deferral_id = cur.lastrowid
            if arbiter is not None:
                wakeup = self._owe_wakeup(
                    conn,
                    c,
                    arbiter["agent_id"],
                    "deferral_propose",
                    f"Dispute {deferral_id} between {c.name} and {', '.join(parties)} waits for "
                    "your decision; read it with status_tree and decide it with agreement_decide.",
                )

        result = row_dict(self.conn, "deferrals", "deferral_id", deferral_id)
        if arbiter is not None:
            result["arbiter"] = arbiter["name"]
            result["next"] = self.next_step(wakeup)
        return result

    def _arbiter(self, conn: sqlite3.Connection, c: Caller, parties: list[str]) -> sqlite3.Row:
        members = [c.agent_id]
        for name in parties:
            row = conn.execute(
                "SELECT agent_id FROM agents WHERE run_id = ? AND name = ? "
                "ORDER BY ended_at IS NOT NULL, started_at DESC LIMIT 1",
                (c.run_id, name),
            ).fetchone()
            if row is None:
                raise LedgerError(f"no agent named {name!r} in this run")
            if row["agent_id"] == c.agent_id:
                raise LedgerError("a dispute names the other side, not the proposer")
            members.append(row["agent_id"])
        chains = [self._ancestors(conn, member) for member in members]
        shared = set.intersection(*(set(chain) for chain in chains))
        arbiter_id = next((agent_id for agent_id in chains[0] if agent_id in shared), None)
        if arbiter_id is None:
            raise LedgerError("the parties share no ancestor in this run")
        return conn.execute("SELECT * FROM agents WHERE agent_id = ?", (arbiter_id,)).fetchone()

    def _ancestors(self, conn: sqlite3.Connection, agent_id: str) -> list[str]:
        return [row["agent_id"] for row in parent_chain(conn, agent_id)][1:]

    def _may_arbitrate(self, conn: sqlite3.Connection, c: Caller, arbiter_id: str) -> bool:
        arbiter = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (arbiter_id,)).fetchone()
        if arbiter is None:
            return False
        if arbiter["agent_id"] == c.agent_id:
            return True
        # A resumed Oracle has a new agent_id under the same name.
        return arbiter["ended_at"] is not None and (arbiter["name"], arbiter["role"]) == (
            c.name,
            c.role,
        )

    def agreement_decide(
        self,
        caller: str,
        agent_id: str,
        deferral_id: int,
        decision: Literal["agreed", "denied"],
        reason: str,
        directive_id: int | None = None,
    ) -> dict:
        if decision not in ("agreed", "denied"):
            raise LedgerError(f"unknown decision {decision!r}")
        c = resolve(self.conn, caller, agent_id)
        row = self.conn.execute(
            "SELECT * FROM deferrals WHERE deferral_id = ?", (deferral_id,)
        ).fetchone()
        if row is None:
            raise LedgerError(f"unknown deferral_id {deferral_id!r}")
        if row["state"] != "open":
            raise LedgerError(
                f"deferral {deferral_id} is already {row['state']}; a decision is final. "
                "File a new deferral to ask again"
            )
        kind = row["kind"] or "file"

        if row["arbiter_agent_id"] is not None:
            if not self._may_arbitrate(self.conn, c, row["arbiter_agent_id"]):
                raise LedgerError(
                    f"deferral {deferral_id} is a dispute between "
                    f"{agent_name(self.conn, row['proposed_by'])} and "
                    f"{', '.join(json.loads(row['parties_json'] or '[]'))}; only their closest "
                    f"shared ancestor, {agent_name(self.conn, row['arbiter_agent_id'])}, "
                    "decides it"
                )
        else:
            proposer = self.conn.execute(
                "SELECT role FROM agents WHERE agent_id = ?", (row["proposed_by"],)
            ).fetchone()
            proposer_role = proposer["role"] if proposer is not None else "oracle"
            parent_role = _PARENT_ROLE.get(proposer_role, "oracle")
            kind_role = _DEFERRAL_LEVEL[kind]
            required_role = max(parent_role, kind_role, key=ROLE_RANK.__getitem__)
            if ROLE_RANK.get(c.role, -1) < ROLE_RANK[required_role]:
                raise LedgerError(
                    f"a {kind} deferral proposed by a {proposer_role} is decided by the "
                    f"{required_role} or above, not a {c.role}. A decider who sees the kind "
                    "is too low denies it with that reason, and the proposer files it again"
                )
            module_id, phase_id = self._deferral_scope(row)
            in_scope = c.run_id == row["run_id"] and (
                c.role == "oracle"
                or (c.role == "manager" and c.phase_id == phase_id)
                or (c.role == "lead" and c.module_id == module_id)
            )
            if not in_scope:
                raise LedgerError(
                    f"deferral {deferral_id} is outside the {c.role} scope of {caller!r}; "
                    "the Lead of its module, the Manager of its phase, or the Oracle decides it"
                )
        if kind == "prd":
            self._require_user_directive(row, directive_id)

        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE deferrals SET state = ?, decided_by = ?, decision_reason = ?, "
                f"directive_id = ?, decided_at = {NOW} WHERE deferral_id = ?",
                (decision, c.agent_id, reason, directive_id, deferral_id),
            )

        return row_dict(self.conn, "deferrals", "deferral_id", deferral_id)

    def _require_user_directive(self, row: sqlite3.Row, directive_id: int | None) -> None:
        directive = self.conn.execute(
            "SELECT 1 FROM directives WHERE directive_id = ? AND run_id = ? "
            "AND source = 'user_chat' AND created_at >= ?",
            (directive_id, row["run_id"], row["created_at"]),
        ).fetchone()
        if directive is None:
            raise LedgerError(
                f"deferral {row['deferral_id']} changes what the PRD asks for, which the user "
                "decides: ask the user, record the answer with directive_submit(source="
                "'user_chat', ...), and pass that directive_id"
            )

    def _deferral_scope(self, row: sqlite3.Row) -> tuple[int | None, int | None]:
        return work_scope(self.conn, row["file_id"], row["proposed_by"])

    # -- Versions -----------------------------------------------------------------

    def version_restore(self, caller: str, agent_id: str, version_id: int) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "coder")
        version_row = self.conn.execute(
            "SELECT * FROM versions WHERE version_id = ?", (version_id,)
        ).fetchone()
        if version_row is None:
            raise LedgerError(f"unknown version_id {version_id!r}")
        file_row = self.conn.execute(
            "SELECT * FROM files WHERE file_id = ?", (version_row["file_id"],)
        ).fetchone()
        if file_row is None or file_row["owner_agent_id"] != c.name:
            raise LedgerError(f"{caller!r} does not own the file for version {version_id!r}")

        # A test file's version is stored under its source file's id, so the handoff that
        # names it says which path it belongs to.
        is_test_version = self.conn.execute(
            "SELECT 1 FROM handoffs WHERE file_id = ? AND test_version_id = ?",
            (file_row["file_id"], version_id),
        ).fetchone()
        restored_path = file_row["test_path"] if is_test_version else file_row["path"]
        target_path = self.repo_root / restored_path
        if version_row["deleted"]:
            target_path.unlink(missing_ok=True)
        elif version_row["stored_path"]:
            records_dir = ledger_path(self.repo_root).parent
            versions.restore_version(records_dir, version_row["stored_path"], target_path)
        else:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_bytes(version_row["content"])

        with write_tx(self.conn) as conn:
            # The file changed under its last self-review, as with file_delete.
            conn.execute(
                f"UPDATE files SET stale_since = {NOW} WHERE file_id = ?",
                (file_row["source_file_id"] or file_row["file_id"],),
            )
            self._log_event(conn, agent_id, c.role, c.role, "version_restore")

        return {"file_id": file_row["file_id"], "path": restored_path, "version_id": version_id}

    # -- Reporting ------------------------------------------------------------------

    def status_tree(self, caller: str, agent_id: str, include_prd: bool = False) -> dict:
        conn = self.conn
        resolve(conn, caller, agent_id)
        run = self._active_run(conn)
        run_id = run["run_id"]
        phases = []
        for phase in conn.execute(
            "SELECT * FROM phases WHERE run_id = ? ORDER BY ordinal", (run_id,)
        ).fetchall():
            modules = []
            for module in conn.execute(
                "SELECT * FROM modules WHERE phase_id = ? ORDER BY module_id",
                (phase["phase_id"],),
            ).fetchall():
                files = []
                for file_row in conn.execute(
                    "SELECT * FROM files WHERE module_id = ? ORDER BY file_id",
                    (module["module_id"],),
                ).fetchall():
                    latest_handoff = conn.execute(
                        "SELECT * FROM handoffs WHERE file_id = ? ORDER BY handoff_id DESC LIMIT 1",
                        (file_row["file_id"],),
                    ).fetchone()
                    lead_review = latest_lead_review(conn, file_row["file_id"])
                    files.append(
                        {
                            "file_id": file_row["file_id"],
                            "path": file_row["path"],
                            # files.owner_agent_id holds the owner's agent name.
                            "owner": file_row["owner_agent_id"],
                            "state": file_row["state"],
                            "no_test_reason": file_row["no_test_reason"],
                            "latest_handoff_state": (
                                latest_handoff["state"] if latest_handoff is not None else None
                            ),
                            "latest_lead_scores": (
                                self._scores_for(lead_review["review_id"])
                                if lead_review is not None
                                else {}
                            ),
                        }
                    )
                modules.append(
                    {
                        "module_id": module["module_id"],
                        "name": module["name"],
                        "state": module["state"],
                        "files": files,
                    }
                )
            phases.append(
                {
                    "phase_id": phase["phase_id"],
                    "name": phase["name"],
                    "state": phase["state"],
                    "modules": modules,
                }
            )

        return {
            "run": run_summary(run, include_prd),
            "phases": phases,
            "agents": live_agents(conn, run_id),
            "open_findings": open_findings(conn, run_id),
            "fixes": fix_briefs(conn, run_id),
        }

    def analytics_query(self, caller: str, agent_id: str, sql: str) -> dict:
        c = resolve(self.conn, caller, agent_id)
        require_role(c, "oracle")
        stripped = sql.strip().rstrip(";")
        if ";" in stripped or not _SELECT_RE.match(stripped):
            raise LedgerError("only a single SELECT statement is allowed")

        conn = open_readonly(ledger_path(self.repo_root))
        try:
            cursor = conn.execute(stripped)
            rows = cursor.fetchmany(500)
            return {"rows": [dict(row) for row in rows]}
        except sqlite3.Error as exc:
            raise LedgerError(f"query failed: {exc}") from exc
        finally:
            conn.close()
