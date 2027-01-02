"""Review of a file by a fresh Coder (settings `review: coder`). Stdlib only."""

from __future__ import annotations

import ast
import json
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import versions
from .drive import findings_named
from .identity import Caller, LedgerError
from .queries import REVIEW_RUNNING

NO_CHANGE = "no change"
FIXED = "fixed"
CANNOT_FIX = "cannot fix"
RESULTS = (NO_CHANGE, FIXED, CANNOT_FIX)

AUTHOR_NOTE = (
    "A fresh Coder reviews this file from the code and this brief alone: add no code comment "
    "and no explanatory note."
)
INSTRUCTIONS = (
    "Review a file another Coder wrote, judging only from the code at `path` and `test_path` "
    "and from `requirements`.\n"
    '1. Mark every requirement: {"id": 1, "met": true}, or {"id": 2, "met": false, '
    '"file": <path>, "line": <number>}.\n'
    "2. Fix what is not met; you may clean up. Change nothing when nothing is wrong. Only add "
    "tests: the ledger refuses a changed or removed test line.\n"
    "3. handoff_submit(file_id, open_issues=[], departures=[], review={...}) with one result:\n"
    '- {"result": "no change", "marks": [...], "ratings": [...], "applicable": {...}}: '
    "your own rubric scores, shaped as score_record's.\n"
    '- {"result": "fixed", "marks": [...]}: first tests_run, graph_upsert, and '
    'score_record(kind="self").\n'
    '- {"result": "cannot fix", "marks": [...], "reason": <why>}.'
)
HANDED_OFF = (
    "Your review is handed off. A return is ordinary work on this file: fix it, "
    'score_record(kind="self"), and call handoff_submit without review.'
)

_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")
_NOT_A_REQUIREMENT = re.compile(r"^(?:#.*|```.*|-{3,}|\*{3,})$")
_HOOK_PREFIXES = (
    "setup",
    "setUp",
    "teardown",
    "tearDown",
    "asyncSetUp",
    "asyncTearDown",
    "pytest_",
)
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def review_brief_of(conn: sqlite3.Connection, agent_id: str) -> sqlite3.Row | None:
    brief = conn.execute(
        "SELECT * FROM briefs WHERE acked_by_agent_id = ? ORDER BY brief_id DESC LIMIT 1",
        (agent_id,),
    ).fetchone()
    return brief if brief is not None and brief["review_of_handoff_id"] is not None else None


def active_review(conn: sqlite3.Connection, agent_id: str) -> sqlite3.Row | None:
    brief = review_brief_of(conn, agent_id)
    if brief is None:
        return None
    handed = conn.execute(
        "SELECT 1 FROM handoffs WHERE agent_id = ? AND file_id = ? AND review_result IS NOT NULL",
        (agent_id, brief["file_id"]),
    ).fetchone()
    return None if handed is not None else brief


def require_no_running_review(conn: sqlite3.Connection, handoff_id: int) -> None:
    running = conn.execute(
        f"SELECT b.child_name FROM briefs b WHERE b.review_of_handoff_id = ? AND {REVIEW_RUNNING}",
        (handoff_id,),
    ).fetchone()
    if running is not None:
        raise LedgerError(
            f"a review of this handoff is running ({running['child_name']}); wait for its "
            f"handoff, or agent_release(target_agent_id={running['child_name']!r}) first"
        )


def requirements_of(conn: sqlite3.Connection, file_id: int) -> tuple[list[int], list[dict]]:
    brief = conn.execute(
        "SELECT * FROM briefs WHERE file_id = ? AND child_role = 'coder' AND voided_at IS NULL "
        "AND review_of_handoff_id IS NULL ORDER BY brief_id DESC LIMIT 1",
        (file_id,),
    ).fetchone()
    if brief is None:
        return [], []
    finding_ids = json.loads(brief["finding_ids_json"] or "[]")
    lines = (line.strip() for line in brief["body"].splitlines())
    texts = [_BULLET.sub("", line) for line in lines if not _NOT_A_REQUIREMENT.match(line)]
    texts = [text for text in texts if text]
    if brief["contract"]:
        texts.append(f"Contract: {brief['contract']}")
    texts += [f"Finding {f['finding_id']}: {f['title']}" for f in findings_named(conn, finding_ids)]
    return finding_ids, [{"id": n, "text": text} for n, text in enumerate(texts, 1)]


def latest_handoff(conn: sqlite3.Connection, file_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM handoffs WHERE file_id = ? ORDER BY handoff_id DESC LIMIT 1", (file_id,)
    ).fetchone()


def _writers(conn: sqlite3.Connection, run_id: int | None, path: str) -> set[str]:
    claims = (
        "SELECT f.file_id FROM files f JOIN modules m ON m.module_id = f.module_id "
        "JOIN phases p ON p.phase_id = m.phase_id WHERE p.run_id = ? AND f.path = ?"
    )
    rows = conn.execute(
        f"SELECT a.name AS name FROM handoffs h JOIN agents a ON a.agent_id = h.agent_id "
        f"WHERE h.file_id IN ({claims}) "
        f"UNION SELECT a.name FROM versions v JOIN agents a ON a.agent_id = v.agent_id "
        f"WHERE v.file_id IN ({claims}) "
        f"UNION SELECT child_name FROM briefs WHERE voided_at IS NULL AND file_id IN ({claims}) "
        f"UNION SELECT owner_agent_id FROM files WHERE file_id IN ({claims})",
        (run_id, path) * 4,
    )
    return {row["name"] for row in rows}


def reviewable_handoff(
    conn: sqlite3.Connection,
    c: Caller,
    file_row: sqlite3.Row,
    child_name: str,
    reason: str | None,
) -> sqlite3.Row:
    handoff = latest_handoff(conn, file_row["file_id"])
    if handoff is None or handoff["state"] != "submitted":
        raise LedgerError(f"{file_row['path']} has no submitted handoff to review")
    handoff_id = handoff["handoff_id"]
    if handoff["compared_at"] is not None and handoff["review_result"] != NO_CHANGE:
        raise LedgerError(f"you already scored handoff {handoff_id}; decide it yourself")
    version = conn.execute(
        "SELECT deleted FROM versions WHERE version_id = ?", (handoff["version_id"],)
    ).fetchone()
    if handoff["test_run_id"] is None or version is None or version["deleted"]:
        raise LedgerError(
            f"handoff {handoff_id} has no test run or deletes the file, so no run can prove a "
            "review's change; review it yourself with score_record(kind='lead')"
        )
    undecided = conn.execute(
        "SELECT departure_id FROM departures WHERE handoff_id = ? AND kind = 'departure' "
        "AND ((state = 'open' AND level = 'lead') OR state = 'pushed_back') LIMIT 1",
        (handoff_id,),
    ).fetchone()
    if undecided is not None:
        raise LedgerError(
            f"handoff {handoff_id} carries an undecided or pushed-back departure; call "
            "departure_decide for each, and return_work a pushed-back one, before a review"
        )
    require_no_running_review(conn, handoff_id)
    earlier = (
        handoff["review_result"] is not None
        or conn.execute(
            "SELECT 1 FROM briefs WHERE review_of_handoff_id = ? AND voided_at IS NULL",
            (handoff_id,),
        ).fetchone()
        is not None
    )
    if earlier and not (reason or "").strip():
        raise LedgerError(
            f"handoff {handoff_id} has had its one review; a second one needs reason=<why>"
        )
    if child_name in _writers(conn, c.run_id, file_row["path"]):
        raise LedgerError(
            f"{child_name!r} wrote or already reviewed {file_row['path']}; name a fresh Coder"
        )
    return handoff


def check_marks(marks: object, count: int, repo_root: Path) -> list[dict]:
    if not isinstance(marks, list) or not all(isinstance(m, dict) for m in marks):
        raise LedgerError("review.marks must be a list of {id, met, file, line} objects")
    root = repo_root.resolve()
    seen: set[int] = set()
    for mark in marks:
        number = mark.get("id")
        if type(number) is not int or not 1 <= number <= count:
            raise LedgerError(f"there is no requirement {number!r}; the ids run from 1 to {count}")
        if number in seen:
            raise LedgerError(f"requirement {number} is marked twice")
        seen.add(number)
        met = mark.get("met")
        if not isinstance(met, bool):
            raise LedgerError(f"requirement {number} needs met: true or false")
        if met:
            continue
        file, line = mark.get("file"), mark.get("line")
        found = isinstance(file, str) and (root / file).resolve()
        if not (found and found.is_relative_to(root) and found.is_file()):
            raise LedgerError(f"requirement {number} is not met, so it needs a file and line")
        if type(line) is not int or line < 1:
            raise LedgerError(f"requirement {number} is not met, so it needs a file and line")
    missing = sorted(set(range(1, count + 1)) - seen)
    if missing:
        raise LedgerError(f"requirement(s) {missing} has no mark; mark every one met or not met")
    return marks


def changed_paths(
    conn: sqlite3.Connection,
    repo_root: Path,
    file_row: sqlite3.Row,
    target: Mapping[str, Any],
) -> list[str]:
    saved = [(file_row["path"], target["version_id"])]
    if file_row["test_path"]:
        saved.append((file_row["test_path"], target["test_version_id"]))
    for product in conn.execute(
        "SELECT f.path, MAX(v.version_id) AS version_id FROM files f "
        "JOIN versions v ON v.file_id = f.file_id "
        "WHERE f.source_file_id = ? AND f.released_at IS NULL GROUP BY f.file_id",
        (file_row["file_id"],),
    ):
        saved.append((product["path"], product["version_id"]))
    changed = []
    for path, version_id in saved:
        row = conn.execute(
            "SELECT sha256 FROM versions WHERE version_id = ?", (version_id,)
        ).fetchone()
        if row is None or row["sha256"] != versions.sha256_of(repo_root / path):
            changed.append(path)
    return changed


def weakened_test(path: str, old: str, new: str) -> str | None:
    """Why `new` removes or weakens a test of `old`, or None.

    Every language: each old line stays, in order. Python also: each old statement keeps its
    syntax tree, and an addition is a new function, class, or import that rebinds no old name.
    A line added inside a test of another language is not detected.
    """
    remaining = iter(new.splitlines())
    for number, line in enumerate(old.splitlines(), 1):
        if line not in remaining:
            return f"line {number} of {path} is removed or changed"
    if not path.endswith(".py"):
        return None
    try:
        before, after = ast.parse(old), ast.parse(new)
    except (SyntaxError, ValueError):
        return None
    return _changed_statements(before.body, after.body, (ast.Import, ast.ImportFrom))


def _bound(statement: ast.stmt) -> set[str]:
    if isinstance(statement, _DEFINITIONS):
        return {statement.name}
    if isinstance(statement, (ast.Import, ast.ImportFrom)):
        return {alias.asname or alias.name.partition(".")[0] for alias in statement.names}
    if isinstance(statement, ast.Assign):
        return {n.id for t in statement.targets for n in ast.walk(t) if isinstance(n, ast.Name)}
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return {statement.target.id}
    return set()


def _header(node: ast.ClassDef) -> list[str]:
    return [ast.dump(part) for part in (*node.decorator_list, *node.bases, *node.keywords)]


def _changed_statements(
    old: list[ast.stmt], new: list[ast.stmt], imports: tuple[type[ast.stmt], ...]
) -> str | None:
    added: list[ast.stmt] = []
    position = 0
    for statement in old:
        while position < len(new):
            candidate = new[position]
            position += 1
            if isinstance(statement, ast.ClassDef) and isinstance(candidate, ast.ClassDef):
                if candidate.name == statement.name and _header(candidate) == _header(statement):
                    inner = _changed_statements(statement.body, candidate.body, ())
                    if inner is not None:
                        return inner
                    break
            if ast.dump(candidate) == ast.dump(statement):
                break
            added.append(candidate)
        else:
            return f"the statement at line {statement.lineno} is changed"
    added += new[position:]
    taken = set().union(*map(_bound, old))
    for statement in added:
        where = f"the addition at line {statement.lineno}"
        if not isinstance(statement, (*_DEFINITIONS, *imports)):
            return f"{where} is not a new function, class, or import"
        names = _bound(statement)
        if names & taken or "*" in names:
            return f"{where} rebinds {sorted(names & taken) or '*'}"
        taken |= names
        if isinstance(statement, _DEFINITIONS) and (
            statement.name.startswith(_HOOK_PREFIXES)
            or any("autouse" in ast.dump(d) for d in statement.decorator_list)
        ):
            return f"{where} runs around the existing tests"
    return None
