from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import (
    all_applicable,
    all_ratings,
    as_session,
    bootstrap_module,
    file_id_for,
    go_idle,
    insert_passing_test_run,
    make_host,
    register_agent,
    settings_text,
    spawn_coder,
    write_module,
)

from swarm_ledger import repo
from swarm_ledger.db import write_tx
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger

_PYTHON = f'"{sys.executable}"' if " " in sys.executable else sys.executable
_TEST_COMMAND = f"{_PYTHON} -m pytest -q -p no:cacheprovider {{target}}"
_GRAPH_MODULES = {"good": "add", "disagree": "sub", "low": "mul"}


pytestmark = pytest.mark.usefixtures("claude_sessions")


@pytest.fixture
def host(tmp_path: Path, repo_root: Path) -> Path:
    root = make_host(tmp_path / "host", settings_text(test_command=_TEST_COMMAND))
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests").mkdir()

    for name, symbol in _GRAPH_MODULES.items():
        write_module(root, name, symbol)

    knowledge_dir = root / "knowledge"
    knowledge_dir.mkdir()
    graph_path = knowledge_dir / "code_graph.db"
    shutil.copyfile(repo_root / "knowledge" / "code_graph.db", graph_path)

    conn = sqlite3.connect(str(graph_path))
    try:
        for name, symbol in _GRAPH_MODULES.items():
            node_id = f"oversighttest_{name}"
            conn.execute(
                "INSERT INTO node (id, kind, description) VALUES (?, 'function', ?)",
                (node_id, f"test fixture for {name}"),
            )
            conn.execute(
                "INSERT INTO anchor (node_id, ord, path, base, symbol) VALUES (?, 0, ?, ?, ?)",
                (node_id, f"pkg/{name}.py", f"{name}.py", symbol),
            )
        conn.commit()
    finally:
        conn.close()

    return root


def _review_scores() -> list[dict]:
    return [
        {"dimension": "completeness", "value": 10, "reason": None},
        {"dimension": "integration", "value": 10, "reason": None},
        {"dimension": "open_items", "value": 10, "reason": None},
    ]


def _spawn_coder(
    ledger: Ledger,
    ctx: dict,
    slug: str,
    path: str,
    test_path: str | None,
    no_test_reason: str | None = None,
) -> dict:
    return spawn_coder(
        ledger, ctx, f"coder-p1-module-1-{slug}", path, test_path, no_test_reason=no_test_reason
    )


def _approve_file(
    ledger: Ledger,
    ctx: dict,
    slug: str,
    path: str,
    test_path: str | None,
    lead_overrides: dict[str, int] | None = None,
    no_test_reason: str | None = None,
) -> int:
    coder = _spawn_coder(ledger, ctx, slug, path, test_path, no_test_reason)
    coder_name = coder["name"]
    file_id = file_id_for(ledger, path)
    ledger.score_record(
        coder_name, coder["agent_id"], file_id, all_ratings(10), all_applicable(), "self"
    )
    handoff = ledger.handoff_submit(coder_name, coder["agent_id"], file_id, [], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        all_ratings(10, overrides=lead_overrides),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    return file_id


def _release_lead(ledger: Ledger, ctx: dict) -> None:
    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])


def _hand_up_phase(ledger: Ledger, ctx: dict) -> dict:
    return ledger.phase_update(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["phase_id"], "handed_up"
    )


# -- module_review --------------------------------------------------------------------------


def test_module_review_refuses_a_caller_that_is_not_the_module_s_manager(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    other = ledger.phase_add("oracle", ctx["oracle_id"], "phase-2")
    ledger.phase_update("oracle", ctx["oracle_id"], other["phase_id"], "unlocked")
    ledger.brief_create(
        "oracle",
        ctx["oracle_id"],
        "mgr-p2-phase-2",
        "manager",
        "opus",
        "Own p2-phase-2.",
        phase_id=other["phase_id"],
    )
    register_agent(ledger, "mgr-2-agent", "manager", parent_agent_id=ctx["oracle_id"])
    manager_2 = ledger.brief_ack("mgr-p2-phase-2", "mgr-2-agent")

    with pytest.raises(LedgerError, match="not the Manager"):
        ledger.module_review(
            "mgr-p2-phase-2", manager_2["agent_id"], ctx["module_id"], "accepted", "ok"
        )


def test_module_review_refuses_a_file_that_is_not_approved_or_incomplete(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "pkg/good.py",
        "tests/test_good.py",
        "coder-p1-module-1-c1",
    )
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")

    with pytest.raises(LedgerError, match="not approved or incomplete"):
        ledger.module_review(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["module_id"], "accepted", "ok"
        )


def test_module_review_refuses_without_a_passing_test_run(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")

    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.module_review(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["module_id"], "accepted", "ok"
        )


def test_module_review_accepted_succeeds_with_an_agreeing_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")

    result = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "looks good",
        scores=_review_scores(),
    )
    assert result["outcome"] == "accepted"
    assert result["kind"] == "manager"


def _insert_test_run(
    ledger: Ledger,
    run_id: int,
    agent_id: str,
    scope: str,
    *,
    target: str | None = None,
    passed: int = 1,
    errors: int = 0,
) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO test_runs (run_id, agent_id, scope, target, command, exit_code, "
            "passed, failed, errors, skipped, output, state) "
            "VALUES (?, ?, ?, ?, 'x', 0, ?, 0, ?, 0, '', 'done')",
            (run_id, agent_id, scope, target, passed, errors),
        )


def test_module_review_refuses_a_run_that_passed_no_test(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _insert_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase", passed=0)

    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.module_review(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            ctx["module_id"],
            "accepted",
            "ok",
            scores=_review_scores(),
        )


def test_module_review_accepts_a_run_whose_target_covers_the_module(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _insert_test_run(ledger, ctx["run_id"], ctx["lead"]["agent_id"], "module", target="tests")

    result = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "ok",
        scores=_review_scores(),
    )
    assert result["outcome"] == "accepted"


def test_module_review_refuses_a_run_of_another_target(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _insert_test_run(
        ledger,
        ctx["run_id"],
        ctx["lead"]["agent_id"],
        "module",
        target="tests/test_other.py",
    )

    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.module_review(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            ctx["module_id"],
            "accepted",
            "ok",
            scores=_review_scores(),
        )


def _review_module(ledger: Ledger, ctx: dict) -> dict:
    return ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "ok",
        scores=_review_scores(),
    )


def test_a_phase_run_counts_for_a_module_when_it_covers_that_module_s_tests(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    manager_id = ctx["manager"]["agent_id"]
    other = ledger.module_add("mgr-p1-phase-1", manager_id, ctx["phase_id"], "module-2")
    ledger.claim_file(
        "mgr-p1-phase-1",
        manager_id,
        "pkg/low.py",
        "other/test_low.py",
        "coder-p1-module-2-low",
        module_id=other["module_id"],
    )
    _insert_test_run(ledger, ctx["run_id"], manager_id, "phase", target="tests")

    assert _review_module(ledger, ctx)["outcome"] == "accepted"


@pytest.mark.parametrize("target", [".", "./", "./tests", "tests/", "./tests/test_good.py"])
def test_module_review_compares_the_run_target_as_a_path(ledger: Ledger, target: str) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _insert_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase", target=target)

    assert _review_module(ledger, ctx)["outcome"] == "accepted"


def _set_test_paths(ledger: Ledger, paths: dict[str, str]) -> None:
    with write_tx(ledger.conn) as conn:
        for source, test_path in paths.items():
            conn.execute("UPDATE files SET test_path = ? WHERE path = ?", (test_path, source))
    for test_path in paths.values():
        (ledger.repo_root / test_path).parent.mkdir(parents=True, exist_ok=True)


@pytest.mark.parametrize(
    "target", ["./...", "./pkg/...", "./pkg/a/...", "./pkg/a", "...", "example.com/m/pkg/..."]
)
def test_module_review_reads_a_go_package_pattern_as_its_folder(
    ledger: Ledger, target: str
) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _set_test_paths(ledger, {"pkg/good.py": "pkg/a/a_test.go"})
    _insert_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase", target=target)

    assert _review_module(ledger, ctx)["outcome"] == "accepted"


@pytest.mark.parametrize(
    ("tests", "used", "needed"),
    [
        (("pkg/a/a_test.go",), "./other/...", "./pkg/a"),
        (("pkg/a/a_test.go", "pkg/b/b_test.go"), "./pkg/a", "./pkg/..."),
        (("pkg/a/a_test.go", "cmd/b_test.go"), "./pkg/...", "./..."),
    ],
)
def test_module_review_suggests_a_go_target_that_it_accepts(
    ledger: Ledger, tests: tuple[str, ...], used: str, needed: str
) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    sources = ["pkg/good.py", "pkg/low.py"][: len(tests)]
    for source in sources:
        name = Path(source).stem
        _approve_file(ledger, ctx, name, source, f"tests/test_{name}.py")
    _set_test_paths(ledger, dict(zip(sources, tests)))
    (ledger.repo_root / "other").mkdir()
    _insert_test_run(ledger, ctx["run_id"], manager_id, "phase", target=used)

    with pytest.raises(LedgerError, match="no passing test run") as refused:
        _review_module(ledger, ctx)
    assert f"target={needed!r}" in str(refused.value)

    _insert_test_run(ledger, ctx["run_id"], manager_id, "phase", target=needed)
    assert _review_module(ledger, ctx)["outcome"] == "accepted"


@pytest.mark.parametrize(
    "target",
    [
        "good",
        "test",
        "tests/test_goo",
        "tests/test_*.py",
        "test_good\\.py$",
        "test_good.py",
        "cart::adds_an_item",
        "{root}/tests",
    ],
)
def test_module_review_accepts_a_target_it_cannot_rule_out(ledger: Ledger, target: str) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    target = target.replace("{root}", ledger.repo_root.as_posix())
    _insert_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase", target=target)

    assert _review_module(ledger, ctx)["outcome"] == "accepted"


@pytest.mark.parametrize(
    "target",
    [
        "tests/test_other.py",
        "pkg",
        "tests/test_good.py::test_add",
        "tests/test_good.py::test_add[1]",
        "tests/test_good.py/../test_other.py",
    ],
)
def test_module_review_names_the_target_it_needs(ledger: Ledger, target: str) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _insert_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase", target=target)

    with pytest.raises(LedgerError) as refused:
        _review_module(ledger, ctx)

    message = str(refused.value)
    assert "no passing test run" in message
    assert repr(target) in message
    assert "target='tests/test_good.py'" in message


def test_module_review_refuses_a_run_with_an_error(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _insert_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase", errors=1)

    with pytest.raises(LedgerError, match="no passing test run"):
        _review_module(ledger, ctx)


def test_a_lead_cannot_score_the_same_handoff_twice(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = _spawn_coder(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    file_id = file_id_for(ledger, "pkg/good.py")
    ledger.score_record(
        coder["name"], coder["agent_id"], file_id, all_ratings(10), all_applicable(), "self"
    )
    ledger.handoff_submit(coder["name"], coder["agent_id"], file_id, [], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        all_ratings(3, reason="needs work"),
        all_applicable(),
        "lead",
    )

    with pytest.raises(LedgerError, match="already"):
        ledger.score_record(
            "lead-p1-module-1",
            ctx["lead"]["agent_id"],
            file_id,
            all_ratings(10),
            all_applicable(),
            "lead",
        )


def test_a_lead_score_keeps_the_reason_it_was_given(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = _spawn_coder(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    file_id = file_id_for(ledger, "pkg/good.py")
    ledger.score_record(
        coder["name"], coder["agent_id"], file_id, all_ratings(10), all_applicable(), "self"
    )
    ledger.handoff_submit(coder["name"], coder["agent_id"], file_id, [], [])
    recorded = ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        all_ratings(7, reason="the edge case is untested"),
        all_applicable(),
        "lead",
    )

    stored = {r.reason for r in ledger._ratings_for(recorded["review_id"])}
    assert stored == {"the edge case is untested"}


def test_approve_refuses_a_file_edited_after_the_comparison(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = _spawn_coder(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    file_id = file_id_for(ledger, "pkg/good.py")
    ledger.score_record(
        coder["name"], coder["agent_id"], file_id, all_ratings(10), all_applicable(), "self"
    )
    handoff = ledger.handoff_submit(coder["name"], coder["agent_id"], file_id, [], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        all_ratings(10),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    (ledger.repo_root / "pkg" / "good.py").write_text(
        "def add(a, b):\n    return a + b + 0\n", encoding="utf-8"
    )

    with pytest.raises(LedgerError, match="changed after"):
        ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])


def test_a_released_claim_that_was_claimed_again_does_not_block_module_review(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    lead = ctx["lead"]["agent_id"]
    first = ledger.claim_file(
        "lead-p1-module-1", lead, "pkg/good.py", "tests/test_good.py", "coder-p1-module-1-old"
    )
    ledger.release_file("lead-p1-module-1", lead, "pkg/good.py")
    _approve_file(ledger, ctx, "new", "pkg/good.py", "tests/test_good.py")
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")

    state = ledger.conn.execute(
        "SELECT state FROM files WHERE file_id = ?", (first["file_id"],)
    ).fetchone()["state"]
    assert state == "superseded"
    result = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "looks good",
        scores=_review_scores(),
    )
    assert result["outcome"] == "accepted"


def test_module_review_refuses_missing_disagreement_notes(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    file_id = _approve_file(
        ledger,
        ctx,
        "disagree",
        "pkg/disagree.py",
        "tests/test_disagree.py",
        lead_overrides={"testing": 9},
    )
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")

    with pytest.raises(LedgerError, match=f"disagreement_notes needs a non-empty note.*{file_id}"):
        ledger.module_review(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["module_id"], "accepted", "ok"
        )

    accepted = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "ok",
        disagreement_notes={str(file_id): "self and lead disagreed on testing; lead's stands"},
        scores=_review_scores(),
    )
    assert accepted["outcome"] == "accepted"


def test_module_review_returned_owes_the_live_lead_a_wake_up(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    as_session(ledger, ctx["lead"]["agent_id"], "host-r1-lead-p1-module-1")
    result = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "returned",
        "needs more work",
    )
    assert result["outcome"] == "returned"
    assert result["lead_ended"] is False
    assert result["next"] is not None

    module_row = ledger.conn.execute(
        "SELECT state FROM modules WHERE module_id = ?", (ctx["module_id"],)
    ).fetchone()
    assert module_row["state"] == "returned"


def _module_state(ledger: Ledger, module_id: int) -> str:
    return ledger.conn.execute(
        "SELECT state FROM modules WHERE module_id = ?", (module_id,)
    ).fetchone()["state"]


def test_an_accepted_module_review_approves_a_returned_module(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _release_lead(ledger, ctx)
    manager = ("mgr-p1-phase-1", ctx["manager"]["agent_id"])
    ledger.module_review(*manager, ctx["module_id"], "returned", "needs more work")
    assert _module_state(ledger, ctx["module_id"]) == "returned"
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")

    ledger.module_review(*manager, ctx["module_id"], "accepted", "ok", scores=_review_scores())

    assert _module_state(ledger, ctx["module_id"]) == "approved"


def test_approving_a_phase_approves_every_module_of_it(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=_review_scores()
    )
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE modules SET state = 'returned' WHERE module_id = ?", (ctx["module_id"],)
        )

    ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")

    assert _module_state(ledger, ctx["module_id"]) == "approved"


def test_module_review_returned_reports_when_the_lead_has_ended(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _release_lead(ledger, ctx)

    result = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "returned",
        "needs more work",
    )
    assert result["lead_ended"] is True
    assert result["next"] is None


# -- the phase_update(handed_up) gate --------------------------------------------------------


def test_phase_update_handed_up_refuses_without_an_accepted_module_review(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _release_lead(ledger, ctx)

    with pytest.raises(LedgerError, match="module_review"):
        ledger.phase_update(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["phase_id"], "handed_up"
        )


def test_phase_update_handed_up_succeeds_after_an_accepted_module_review(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _release_lead(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")
    ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "ok",
        scores=_review_scores(),
    )

    phase = _hand_up_phase(ledger, ctx)
    assert phase["state"] == "handed_up"


# -- phase_review ----------------------------------------------------------------------------


def _accept_module_and_hand_up(ledger: Ledger, ctx: dict) -> None:
    _release_lead(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")
    ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "ok",
        scores=_review_scores(),
    )
    _hand_up_phase(ledger, ctx)


def test_phase_review_refuses_when_the_phase_is_not_handed_up(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="not handed_up"):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")


def test_phase_review_refuses_without_a_passing_full_test_run(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)

    with pytest.raises(LedgerError, match="scope 'full'"):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")


def test_phase_review_accepted_succeeds(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    result = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ship it", scores=_review_scores()
    )
    assert result["outcome"] == "accepted"
    assert result["kind"] == "oracle"


def test_phase_review_refuses_a_full_run_whose_build_failed_and_shows_the_output(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    ledger.profile_set("oracle", ctx["oracle_id"], build_command="npm run build")
    insert_passing_test_run(
        ledger,
        ctx["run_id"],
        ctx["oracle_id"],
        "full",
        build=("npm run build", 1, "x" * 5000 + "Module not found: next/headers"),
    )

    with pytest.raises(LedgerError, match="build") as raised:
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")
    message = str(raised.value)
    assert "npm run build" in message
    assert "Module not found: next/headers" in message
    assert len(message) < 3500


def test_phase_review_refuses_a_full_run_with_no_build_when_the_profile_has_one(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    ledger.profile_set("oracle", ctx["oracle_id"], build_command="npm run build")

    with pytest.raises(LedgerError, match="npm run build"):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")


def test_phase_review_accepts_a_full_run_whose_build_passed(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    ledger.profile_set("oracle", ctx["oracle_id"], build_command="npm run build")
    insert_passing_test_run(
        ledger, ctx["run_id"], ctx["oracle_id"], "full", build=("npm run build", 0, "built")
    )

    result = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ship it", scores=_review_scores()
    )
    assert result["outcome"] == "accepted"


def test_phase_review_refuses_code_the_graph_maps_without_a_test_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", None)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    with pytest.raises(LedgerError, match=r"\(pkg/good.py\) contain functions .* no test_path"):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")


def test_re_claiming_an_approved_untested_file_with_a_test_clears_the_gate(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    first = _approve_file(ledger, ctx, "good", "pkg/good.py", None)
    second = _approve_file(ledger, ctx, "good-r2", "pkg/good.py", "tests/test_good.py")
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    states = dict(ledger.conn.execute("SELECT file_id, state FROM files").fetchall())
    assert states[first] == "superseded"
    assert states[second] == "approved"
    result = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=_review_scores()
    )
    assert result["outcome"] == "accepted"


def test_a_file_without_code_in_the_graph_needs_no_test_file(ledger: Ledger, host: Path) -> None:
    (host / "pkg" / "notes.txt").write_text("notes\n", encoding="utf-8")
    conn = sqlite3.connect(str(host / "knowledge" / "code_graph.db"))
    try:
        conn.execute("INSERT INTO node (id, kind, description) VALUES ('notes', 'doc', 'Notes.')")
        conn.execute(
            "INSERT INTO anchor (node_id, ord, path, base, symbol) "
            "VALUES ('notes', 0, 'pkg/notes.txt', 'notes.txt', NULL)"
        )
        conn.commit()
    finally:
        conn.close()
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "notes", "pkg/notes.txt", None)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    result = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=_review_scores()
    )
    assert result["outcome"] == "accepted"


def _accepted_phase_review(ledger: Ledger, ctx: dict) -> dict:
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    return ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=_review_scores()
    )


def test_phase_review_skips_an_untested_file_whose_path_no_longer_exists(
    ledger: Ledger, host: Path
) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", None)
    (host / "pkg" / "good.py").unlink()

    assert _accepted_phase_review(ledger, ctx)["outcome"] == "accepted"


def test_phase_review_skips_a_file_claimed_with_a_no_test_reason(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", None, no_test_reason="constants only")

    assert _accepted_phase_review(ledger, ctx)["outcome"] == "accepted"


def test_phase_review_accepts_a_test_file_claimed_with_its_own_path_as_test_path(
    ledger: Ledger, host: Path
) -> None:
    conn = sqlite3.connect(str(host / "knowledge" / "code_graph.db"))
    try:
        conn.execute("INSERT INTO node (id, kind, description) VALUES ('t_good', 'test', 'Tests.')")
        conn.execute(
            "INSERT INTO anchor (node_id, ord, path, base, symbol) "
            "VALUES ('t_good', 0, 'tests/test_good.py', 'test_good.py', 'test_add')"
        )
        conn.commit()
    finally:
        conn.close()
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "tgood", "tests/test_good.py", "tests/test_good.py")

    assert _accepted_phase_review(ledger, ctx)["outcome"] == "accepted"


def test_the_untested_refusal_names_both_ways_out(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_file(ledger, ctx, "good", "pkg/good.py", None)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    with pytest.raises(LedgerError) as refused:
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")

    text = str(refused.value)
    assert "test_path equal to its own path" in text
    assert "no_test_reason" in text


def test_claim_file_stores_a_no_test_reason_and_refuses_a_bad_one(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead = ("lead-p1-module-1", ctx["lead"]["agent_id"])

    with pytest.raises(LedgerError, match="no_test_reason.*test_path"):
        ledger.claim_file(
            *lead, "pkg/good.py", "tests/test_good.py", "coder-p1-module-1-a", no_test_reason="x"
        )
    for blank in ("", "   "):
        with pytest.raises(LedgerError, match="non-empty"):
            ledger.claim_file(
                *lead, "pkg/good.py", None, "coder-p1-module-1-a", no_test_reason=blank
            )

    claimed = ledger.claim_file(
        *lead, "pkg/good.py", None, "coder-p1-module-1-a", no_test_reason="  constants only  "
    )
    assert claimed["no_test_reason"] == "constants only"
    assert (
        ledger.claim_file(*lead, "pkg/mul.py", None, "coder-p1-module-1-b")["no_test_reason"]
        is None
    )


def test_status_tree_lists_a_files_no_test_reason(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _spawn_coder(ledger, ctx, "good", "pkg/good.py", None, no_test_reason="constants only")
    _spawn_coder(ledger, ctx, "low", "pkg/low.py", "tests/test_low.py")

    files = {
        f["path"]: f
        for f in ledger.status_tree("oracle", ctx["oracle_id"])["phases"][0]["modules"][0]["files"]
    }

    assert files["pkg/good.py"]["no_test_reason"] == "constants only"
    assert files["pkg/low.py"]["no_test_reason"] is None


def test_the_report_lists_a_files_no_test_reason(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _spawn_coder(ledger, ctx, "good", "pkg/good.py", None, no_test_reason="constants only")

    text = ledger.report_build("oracle", ctx["oracle_id"])["text"]

    assert "- pkg/good.py -- claimed" in text
    assert "no test file: constants only" in text


def test_phase_review_refuses_missing_low_score_notes(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = _spawn_coder(ledger, ctx, "low", "pkg/low.py", "tests/test_low.py")
    file_id = file_id_for(ledger, "pkg/low.py")
    ledger.score_record(
        coder["name"], coder["agent_id"], file_id, all_ratings(10), all_applicable(), "self"
    )
    handoff = ledger.handoff_submit(coder["name"], coder["agent_id"], file_id, ["blocked"], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        all_ratings(10, overrides={"testing": 5}),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    ledger.accept_incomplete(
        "lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"], "blocked"
    )

    _release_lead(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")
    ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "ok",
        scores=_review_scores(),
    )
    _hand_up_phase(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    with pytest.raises(LedgerError, match=f"low_score_notes needs a non-empty note.*{file_id}"):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")

    accepted = ledger.phase_review(
        "oracle",
        ctx["oracle_id"],
        ctx["phase_id"],
        "accepted",
        "ok",
        low_score_notes={str(file_id): "recorded shortfall, acceptable for this run"},
        scores=_review_scores(),
    )
    assert accepted["outcome"] == "accepted"


def test_a_lead_recorded_departure_gates_module_review_and_phase_review(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    departure = ledger.departure_record(
        "lead-p1-module-1", ctx["lead"]["agent_id"], "skipped the lint rule for speed"
    )
    departure_id = departure["departure_id"]
    insert_passing_test_run(ledger, ctx["run_id"], manager_id, "phase")

    with pytest.raises(
        LedgerError, match=rf"\[{departure_id}\] in the module.*waits on the Manager"
    ):
        ledger.module_review("mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok")

    ledger.departure_decide(
        "mgr-p1-phase-1", manager_id, departure_id, "agree", "fine for this run"
    )
    _release_lead(ledger, ctx)
    ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=_review_scores()
    )
    _hand_up_phase(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")

    with pytest.raises(LedgerError, match=rf"\[{departure_id}\] in the phase are not signed off"):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")

    ledger.departure_decide("oracle", ctx["oracle_id"], departure_id, "agree", "acceptable")
    accepted = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=_review_scores()
    )
    assert accepted["outcome"] == "accepted"
    assert json.loads(accepted["details_json"]) == {
        "low_score_notes": {},
        "review_scores": _review_scores(),
    }


def test_phase_review_returned_owes_the_live_manager_a_wake_up(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    as_session(ledger, ctx["manager"]["agent_id"], "host-r1-mgr-p1-phase-1")

    result = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "returned", "not ready"
    )
    assert result["outcome"] == "returned"
    assert result["manager_ended"] is False
    assert result["next"] is not None

    phase_row = ledger.conn.execute(
        "SELECT state FROM phases WHERE phase_id = ?", (ctx["phase_id"],)
    ).fetchone()
    assert phase_row["state"] == "working"


def test_phase_review_returned_reports_when_the_manager_has_ended(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    ledger.agent_release("oracle", ctx["oracle_id"], ctx["manager"]["agent_id"])

    result = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "returned", "not ready"
    )
    assert result["manager_ended"] is True
    assert result["next"] is None


def test_phase_review_returned_posts_its_notes_to_the_managers_inbox(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    file_id = _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _accept_module_and_hand_up(ledger, ctx)
    as_session(ledger, ctx["manager"]["agent_id"], "host-r1-mgr-p1-phase-1")

    result = ledger.phase_review(
        "oracle",
        ctx["oracle_id"],
        ctx["phase_id"],
        "returned",
        "the add function is untested for negatives",
        low_score_notes={str(file_id): "cover negative operands"},
    )
    assert result["next"] is not None
    pointers = [w["pointer"] for w in ledger.owed_wakeups(ctx["oracle_id"])]
    assert pointers == [f"Phase {ctx['phase_id']} was returned; read why with message_inbox."]

    inbox = ledger.message_inbox("mgr-p1-phase-1", ctx["manager"]["agent_id"])
    assert len(inbox["messages"]) == 1
    message = inbox["messages"][0]
    assert message["from_name"] == "oracle"
    assert f"Phase {ctx['phase_id']} was returned" in message["body"]
    assert "the add function is untested for negatives" in message["body"]
    assert f"file {file_id} (pkg/good.py): cover negative operands" in message["body"]


def test_phase_review_returned_posts_to_an_ended_manager_s_name(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    ledger.agent_release("oracle", ctx["oracle_id"], ctx["manager"]["agent_id"])

    ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "returned", "not ready")

    waiting = ledger.conn.execute(
        "SELECT body FROM messages WHERE to_name = 'mgr-p1-phase-1' AND read_at IS NULL"
    ).fetchall()
    assert [row["body"] for row in waiting if "not ready" in row["body"]]


def test_brief_get_returns_the_latest_returned_phase_review_to_the_manager(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    file_id = _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    _accept_module_and_hand_up(ledger, ctx)
    assert ledger.brief_get("mgr-p1-phase-1", "mgr-p1-phase-1")["returned_review"] is None

    ledger.phase_review(
        "oracle",
        ctx["oracle_id"],
        ctx["phase_id"],
        "returned",
        "rework the tests",
        low_score_notes={str(file_id): "negative operands"},
    )

    review = ledger.brief_get("mgr-p1-phase-1", "mgr-p1-phase-1")["returned_review"]
    assert review["outcome"] == "returned"
    assert review["notes"] == "rework the tests"
    assert review["file_notes"] == {str(file_id): "negative operands"}
    assert ledger.brief_get("lead-p1-module-1", "lead-p1-module-1")["returned_review"] is None


def test_module_review_returned_posts_its_notes_to_the_leads_inbox(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    file_id = _approve_file(ledger, ctx, "good", "pkg/good.py", "tests/test_good.py")
    as_session(ledger, ctx["lead"]["agent_id"], "host-r1-lead-p1-module-1")

    result = ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "returned",
        "split the helper out",
        disagreement_notes={str(file_id): "scores disagreed on design"},
    )
    assert result["next"] is not None
    pointers = [w["pointer"] for w in ledger.owed_wakeups(ctx["manager"]["agent_id"])]
    assert pointers == [f"Module {ctx['module_id']} was returned; read why with message_inbox."]

    inbox = ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert len(inbox["messages"]) == 1
    body = inbox["messages"][0]["body"]
    assert f"Module {ctx['module_id']} was returned" in body
    assert "split the helper out" in body
    assert f"file {file_id} (pkg/good.py): scores disagreed on design" in body

    review = ledger.brief_get("lead-p1-module-1", "lead-p1-module-1")["returned_review"]
    assert review["notes"] == "split the helper out"
    assert review["file_notes"] == {str(file_id): "scores disagreed on design"}


# -- the phase_update(approved) gate ---------------------------------------------------------


def test_phase_update_approved_refuses_without_an_accepted_phase_review(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)

    with pytest.raises(LedgerError, match="phase_review"):
        ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")


def test_phase_update_approved_succeeds_after_an_accepted_phase_review(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ship it", scores=_review_scores()
    )

    phase = ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")
    assert phase["state"] == "approved"


def _git(root: Path, *args: str) -> str:
    who = ["-c", "user.email=t@example.com", "-c", "user.name=t"]
    done = subprocess.run(
        ["git", *who, *args], cwd=root, check=True, capture_output=True, text=True
    )
    return done.stdout


def _approve_phase_with_files(
    ledger: Ledger, host: Path, branch: str | None, commit: bool = True
) -> dict:
    (host / "README.md").write_text("base\n", encoding="utf-8")
    _git(host, "init", "-q", "-b", "main")
    _git(host, "config", "user.email", "t@example.com")
    _git(host, "config", "user.name", "t")
    _git(host, "add", "-A")
    _git(host, "commit", "-q", "-m", "init")
    if branch is not None:
        _git(host, "checkout", "-q", "-b", branch)
    ctx = bootstrap_module(ledger)
    lead = ("lead-p1-module-1", ctx["lead"]["agent_id"])
    ledger.claim_file(*lead, "src/a.py", "tests/test_a.py", "coder-p1-module-1-a")
    (host / "src").mkdir()
    (host / "tests").mkdir(exist_ok=True)
    (host / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (host / "tests" / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    (host / "other.py").write_text("not the phase's\n", encoding="utf-8")
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET state = 'approved' WHERE path = 'src/a.py'")
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ship it", scores=_review_scores()
    )
    ledger.settings = replace(ledger.settings, commit_phases=commit)
    return ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")


def test_an_approved_phase_commits_only_its_own_files(ledger: Ledger, host: Path) -> None:
    phase = _approve_phase_with_files(ledger, host, "run-1")

    assert phase["commit"]["committed"] is True
    committed = _git(host, "show", "--name-only", "--format=%s", "HEAD").split()
    assert committed[0] == "p1-phase-1:"
    assert set(committed) >= {"src/a.py", "tests/test_a.py"}
    assert "other.py" not in committed
    assert "?? other.py" in _git(host, "status", "--porcelain")


def test_an_approved_phase_on_the_base_branch_is_not_committed(ledger: Ledger, host: Path) -> None:
    phase = _approve_phase_with_files(ledger, host, None)

    assert phase["state"] == "approved"
    assert phase["commit"]["committed"] is False
    assert "base branch main" in phase["commit"]["reason"]
    assert _git(host, "log", "--format=%s").split() == ["init"]


def test_a_phase_commit_takes_only_plain_files_inside_the_repo(tmp_path: Path) -> None:
    root = tmp_path / "r"
    root.mkdir()
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "checkout", "-q", "-b", "run-1")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (root / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
    (root / "secret.txt").write_text("not the phase's\n", encoding="utf-8")

    result = repo.commit_paths(
        root, None, ["src/a.py", ":(glob)*", "src", "../outside.py", str(root / "x")], "p1: a"
    )

    assert result["committed"] is True and result["paths"] == ["src/a.py"]
    assert _git(root, "show", "--name-only", "--format=", "HEAD").split() == ["src/a.py"]


def test_commit_phases_off_leaves_the_tree_alone(ledger: Ledger, host: Path) -> None:
    phase = _approve_phase_with_files(ledger, host, "run-1", commit=False)

    assert phase["commit"] == {"committed": False, "reason": "commit_phases is off"}


# -- write_report -----------------------------------------------------------------------------


def test_write_report_lists_manager_and_oracle_reviews_and_the_repo_check(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.repo_check("oracle", ctx["oracle_id"])
    _accept_module_and_hand_up(ledger, ctx)
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ship it", scores=_review_scores()
    )

    text = ledger.report_build("oracle", ctx["oracle_id"])["text"]
    assert "## Repo" in text
    assert "Last repo_check: on " in text
    assert '"obvious_start"' not in text
    assert "## Manager and Oracle reviews" in text
    assert "[manager]" in text
    assert "[oracle]" in text


# -- the Stop hook's pending-review reason -----------------------------------------------------


def test_stop_blocks_the_oracle_while_a_handed_up_phase_has_no_oracle_review(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module_and_hand_up(ledger, ctx)
    go_idle(ledger, ctx["manager"]["agent_id"])

    result = events.handle_stop(ledger, {"agent_id": ctx["oracle_id"]})
    assert result is not None
    assert result["decision"] == "block"
    assert "awaiting an Oracle review" in result["reason"]


def _approve_two_test_folders(ledger: Ledger) -> dict:
    ctx = bootstrap_module(ledger)
    for folder, name in (("one", "test_good.py"), ("two", "test_low.py")):
        (ledger.repo_root / folder).mkdir()
        (ledger.repo_root / folder / name).write_text("def test_ok() -> None:\n    pass\n")
    _approve_file(ledger, ctx, "good", "pkg/good.py", "one/test_good.py")
    _approve_file(ledger, ctx, "low", "pkg/low.py", "two/test_low.py")
    return ctx


def test_module_review_accepts_runs_that_together_hold_every_test_file(ledger: Ledger) -> None:
    ctx = _approve_two_test_folders(ledger)
    for folder in ("one", "two"):
        _insert_test_run(ledger, ctx["run_id"], ctx["lead"]["agent_id"], "module", target=folder)

    assert _review_module(ledger, ctx)["outcome"] == "accepted"


def test_module_review_refuses_runs_that_leave_one_test_folder_out(ledger: Ledger) -> None:
    ctx = _approve_two_test_folders(ledger)
    _insert_test_run(ledger, ctx["run_id"], ctx["lead"]["agent_id"], "module", target="one")

    with pytest.raises(LedgerError, match="no passing test run"):
        _review_module(ledger, ctx)


def _settle_two(ledger: Ledger, state: str, delete: bool) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET state = ? WHERE path = 'pkg/low.py'", (state,))
    if delete:
        (ledger.repo_root / "two" / "test_low.py").unlink()


def test_module_review_leaves_out_the_deleted_test_of_an_incomplete_file(ledger: Ledger) -> None:
    ctx = _approve_two_test_folders(ledger)
    _settle_two(ledger, "incomplete", delete=True)
    _insert_test_run(
        ledger, ctx["run_id"], ctx["lead"]["agent_id"], "module", target="one/test_good.py"
    )

    assert _review_module(ledger, ctx)["outcome"] == "accepted"


@pytest.mark.parametrize(("state", "delete"), [("incomplete", False), ("approved", True)])
def test_module_review_still_requires_a_test_that_exists_or_belongs_to_an_approved_file(
    ledger: Ledger, state: str, delete: bool
) -> None:
    ctx = _approve_two_test_folders(ledger)
    _settle_two(ledger, state, delete)
    _insert_test_run(
        ledger, ctx["run_id"], ctx["lead"]["agent_id"], "module", target="one/test_good.py"
    )

    with pytest.raises(LedgerError, match="no passing test run.*two/test_low.py"):
        _review_module(ledger, ctx)


def test_module_review_does_not_combine_a_target_it_cannot_resolve(ledger: Ledger) -> None:
    ctx = _approve_two_test_folders(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET test_path = 'two/low.test.ts' WHERE path = 'pkg/low.py'")
    # The name filter leaves the .ts test out and is unsure about the .py one.
    for target in ("other.test.ts", "two"):
        _insert_test_run(ledger, ctx["run_id"], ctx["lead"]["agent_id"], "module", target=target)

    with pytest.raises(LedgerError, match="no passing test run"):
        _review_module(ledger, ctx)
