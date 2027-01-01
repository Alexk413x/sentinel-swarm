from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from helpers import (
    all_applicable,
    all_ratings,
    bootstrap_module,
    file_id_for,
    spawn_coder,
)
from test_oversight import _TEST_COMMAND, _review_scores, host  # noqa: F401

from swarm_ledger.db import write_tx
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger

pytestmark = pytest.mark.usefixtures("claude_sessions")

LEAD = ("lead-p1-module-1", "lead-agent")
MGR = ("mgr-p1-phase-1", "mgr-agent")


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _repo(ledger: Ledger) -> None:
    root = ledger.repo_root
    shutil.rmtree(root / ".git")
    (root / ".gitignore").write_text(".sentinel-swarm/\n__pycache__/\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")


@pytest.fixture
def ctx(ledger: Ledger) -> dict:
    _repo(ledger)
    return bootstrap_module(ledger)


def _submit(ledger: Ledger, ctx: dict, slug: str, deps: tuple[str, ...] = ()) -> dict:
    path = f"pkg/{slug}.py"
    coder = spawn_coder(ledger, ctx, f"coder-p1-module-1-{slug}", path, f"tests/test_{slug}.py")
    file_id = file_id_for(ledger, path)
    with write_tx(ledger.conn) as conn:
        for dep in deps:
            conn.execute(
                "INSERT INTO file_deps (file_id, depends_on_file_id) VALUES (?, ?)",
                (file_id, file_id_for(ledger, dep)),
            )
    ledger.score_record(
        coder["name"], coder["agent_id"], file_id, all_ratings(10), all_applicable(), "self"
    )
    handoff = ledger.handoff_submit(coder["name"], coder["agent_id"], file_id, [], [])
    return handoff | {"coder": (coder["name"], coder["agent_id"])}


def _approve(ledger: Ledger, handoff: dict) -> dict:
    ledger.score_record(*LEAD, handoff["file_id"], all_ratings(10), all_applicable(), "lead")
    ledger.review_compare(*LEAD, handoff["handoff_id"])
    return ledger.approve(*LEAD, handoff["handoff_id"])


def _module(ledger: Ledger, ctx: dict) -> dict:
    _approve(ledger, _submit(ledger, ctx, "good"))
    return _approve(ledger, _submit(ledger, ctx, "low"))


def _accept(ledger: Ledger, ctx: dict) -> dict:
    return ledger.module_review(*MGR, ctx["module_id"], "accepted", "ok", scores=_review_scores())


def _append(ledger: Ledger, path: str, text: str) -> None:
    target = ledger.repo_root / path
    target.write_text(target.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_module_review_accepts_the_recorded_file_runs(ledger: Ledger, ctx: dict) -> None:
    approved = _module(ledger, ctx)

    assert approved["tests_owed"] == []
    assert _accept(ledger, ctx)["outcome"] == "accepted"


@pytest.mark.parametrize("path", ["pkg/good.py", "tests/test_good.py"])
def test_a_change_after_the_run_needs_a_module_run(ledger: Ledger, ctx: dict, path: str) -> None:
    _module(ledger, ctx)
    _append(ledger, path, "\n# later\n")

    with pytest.raises(LedgerError, match="no passing test run"):
        _accept(ledger, ctx)


def test_a_file_with_no_recorded_run_needs_a_module_run(ledger: Ledger, ctx: dict) -> None:
    _module(ledger, ctx)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE handoffs SET test_run_id = NULL")
        conn.execute("DELETE FROM test_runs WHERE target = 'tests/test_low.py'")

    with pytest.raises(LedgerError, match="no passing test run"):
        _accept(ledger, ctx)


def test_a_later_failed_module_run_is_not_overridden(ledger: Ledger, ctx: dict) -> None:
    _module(ledger, ctx)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO test_runs (run_id, agent_id, scope, target, command, exit_code, "
            "passed, failed, errors, skipped, output, state) "
            "VALUES (?, 'lead-agent', 'module', 'tests/test_low.py', 'x', 1, 0, 1, 0, 0, '', "
            "'done')",
            (ctx["run_id"],),
        )

    with pytest.raises(LedgerError, match="no passing test run"):
        _accept(ledger, ctx)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("test_command_by_scope", {"module": "x {target}"}),
        ("test_command", _TEST_COMMAND.replace("{target}", "tests")),
    ],
    ids=["another-module-command", "no-target"],
)
def test_a_command_that_cannot_prove_coverage_needs_a_module_run(
    ledger: Ledger, ctx: dict, field: str, value: object
) -> None:
    _module(ledger, ctx)
    setattr(ledger.settings, field, value)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE runs SET settings_json = NULL")

    with pytest.raises(LedgerError, match="no passing test run"):
        _accept(ledger, ctx)


def test_an_undeclared_reference_to_another_file_needs_a_module_run(
    ledger: Ledger, ctx: dict
) -> None:
    _append(ledger, "pkg/good.py", "\nfrom pkg import low  # noqa\n")

    approved = _module(ledger, ctx)

    assert approved["tests_owed"] == ["tests/test_good.py", "tests/test_low.py"]
    with pytest.raises(LedgerError, match="no passing test run"):
        _accept(ledger, ctx)


def test_a_declared_dependency_is_covered(ledger: Ledger, ctx: dict) -> None:
    _append(ledger, "pkg/good.py", "\nfrom pkg import low  # noqa\n")
    low = _submit(ledger, ctx, "low")
    good = _submit(ledger, ctx, "good", deps=("pkg/low.py",))
    _approve(ledger, low)

    assert _approve(ledger, good)["tests_owed"] == []
    assert _accept(ledger, ctx)["outcome"] == "accepted"


def test_a_file_run_covers_dependencies_of_dependencies(ledger: Ledger, ctx: dict) -> None:
    _submit(ledger, ctx, "low")
    _submit(ledger, ctx, "disagree", deps=("pkg/low.py",))
    _submit(ledger, ctx, "good", deps=("pkg/disagree.py",))
    row = ledger.conn.execute("SELECT * FROM files WHERE path = 'pkg/good.py'").fetchone()

    assert "pkg/low.py" in ledger._file_scope_paths(row)


def test_handoff_diff_shows_the_change_since_the_repo_and_since_the_last_handoff(
    ledger: Ledger, ctx: dict
) -> None:
    _append(ledger, "pkg/good.py", "\n# first change\n")
    handoff = _submit(ledger, ctx, "good")

    first = ledger.handoff_diff(*LEAD, handoff["handoff_id"])

    assert "+# first change" in first["diff"]
    assert "def add" not in [line[1:] for line in first["diff"].splitlines() if line[:1] == "+"]
    assert first["test_run"]["ok"] is True

    ledger.score_record(*LEAD, handoff["file_id"], all_ratings(10), all_applicable(), "lead")
    ledger.review_compare(*LEAD, handoff["handoff_id"])
    ledger.return_work(*LEAD, handoff["handoff_id"], ["fix"], [])
    _append(ledger, "pkg/good.py", "# second change\n")
    name, agent_id = handoff["coder"]
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE briefs SET last_read_by_child_at = '2999-01-01T00:00:00.000Z'")
    ledger.score_record(
        name, agent_id, handoff["file_id"], all_ratings(10), all_applicable(), "self"
    )
    again = ledger.handoff_submit(name, agent_id, handoff["file_id"], [], [])

    second = ledger.handoff_diff(*MGR, again["handoff_id"])

    assert "+# second change" in second["diff"]
    assert "+# first change" not in second["diff"]


def test_handoff_diff_is_not_for_the_coder(ledger: Ledger, ctx: dict) -> None:
    handoff = _submit(ledger, ctx, "good")

    with pytest.raises(LedgerError):
        name, agent_id = handoff["coder"]
        ledger.handoff_diff(name, agent_id, handoff["handoff_id"])
