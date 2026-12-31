from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import (
    all_applicable,
    as_session,
    bootstrap_module,
    insert_passing_test_run,
    make_host,
    register_agent,
    review_scores,
    settings_text,
    spawn_coder,
)

from swarm_ledger import sessions
from swarm_ledger.db import write_tx
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.rubric import DIMENSIONS

_PYTHON = f'"{sys.executable}"' if " " in sys.executable else sys.executable
_TEST_COMMAND = f"{_PYTHON} -m pytest -q -p no:cacheprovider {{target}}"


pytestmark = pytest.mark.usefixtures("claude_sessions")


@pytest.fixture
def host(tmp_path: Path, repo_root: Path) -> Path:
    root = make_host(tmp_path / "host", settings_text(test_command=_TEST_COMMAND))
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "tests").mkdir()

    (root / "pkg" / "good.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (root / "tests" / "test_good.py").write_text(
        "from pkg.good import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )

    knowledge_dir = root / "knowledge"
    knowledge_dir.mkdir()
    graph_path = knowledge_dir / "code_graph.db"
    shutil.copyfile(repo_root / "knowledge" / "code_graph.db", graph_path)

    conn = sqlite3.connect(str(graph_path))
    try:
        conn.execute(
            "INSERT INTO node (id, kind, description) VALUES ('swarmtest_good', 'function', "
            "'test fixture for good')"
        )
        conn.execute(
            "INSERT INTO anchor (node_id, ord, path, base, symbol) VALUES "
            "('swarmtest_good', 0, 'pkg/good.py', 'good.py', 'add')"
        )
        conn.commit()
    finally:
        conn.close()

    return root


def _all_ratings(value: int = 10) -> list[dict]:
    ratings = []
    for dim_key, _, criteria in DIMENSIONS:
        for criterion_key, _ in criteria:
            ratings.append({"dimension": dim_key, "criterion": criterion_key, "value": value})
    return ratings


def _latest_file_id(ledger: Ledger, path: str) -> int:
    row = ledger.conn.execute(
        "SELECT file_id FROM files WHERE path = ? ORDER BY file_id DESC LIMIT 1", (path,)
    ).fetchone()
    return row["file_id"]


def _approve_good(ledger: Ledger, ctx: dict, coder_name: str = "coder-p1-module-1-good") -> dict:
    """Claims, hands off, and approves pkg/good.py end to end. Returns the handoff row."""
    coder = spawn_coder(ledger, ctx, coder_name, "pkg/good.py", "tests/test_good.py")
    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        coder_name, coder["agent_id"], file_id, _all_ratings(), all_applicable(), "self"
    )
    handoff = ledger.handoff_submit(coder_name, coder["agent_id"], file_id, [], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    approved = ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    return {"coder": coder, "file_id": file_id, "handoff": approved}


# -- cr_open ------------------------------------------------------------------------


def test_cr_open_refuses_a_path_with_no_files_row(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="no module plans"):
        ledger.cr_open(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/unplanned.py", "please add a helper"
        )


def test_cr_open_refuses_when_caller_already_owns_the_path(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    with pytest.raises(LedgerError, match="already owns"):
        ledger.cr_open(
            "coder-p1-module-1-good", coder["agent_id"], "pkg/good.py", "change my own file"
        )


def test_cr_open_routes_to_the_live_owner(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please add validation"
    )
    assert cr["state"] == "open"
    assert cr["to_agent_id"] == "coder-p1-module-1-good-agent"
    assert cr["path"] == "pkg/good.py"


def test_cr_open_falls_back_to_the_lead_once_the_owner_has_ended(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_good(ledger, ctx)  # coder-p1-module-1-good is approved and released
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "one more change"
    )
    assert cr["to_agent_id"] == ctx["lead"]["agent_id"]


# -- cr_accept ----------------------------------------------------------------------


def test_cr_accept_refuses_a_non_recipient(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    with pytest.raises(LedgerError, match="not the recipient"):
        ledger.cr_accept("mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], True, "ok")


def test_cr_accept_refuses_when_not_open(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    with pytest.raises(LedgerError, match="not open"):
        ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "again")


def test_cr_accept_decline_needs_a_non_empty_reason(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    with pytest.raises(LedgerError, match="non-empty reason"):
        ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], False, "")


def test_cr_accept_decline_records_state_and_reason(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    declined = ledger.cr_accept(
        "coder-p1-module-1-good",
        coder["agent_id"],
        cr["cr_id"],
        False,
        "out of scope for this file",
    )
    assert declined["state"] == "declined"
    assert declined["decision_reason"] == "out of scope for this file"
    assert declined["accepted_at"] is None


# -- cr_complete: evidence, not claims -----------------------------------------------


def test_cr_complete_refuses_without_a_fresh_passing_test_run(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.cr_complete("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "done")


def test_cr_complete_succeeds_with_the_coders_own_test_run(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    result = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )
    completed = ledger.cr_complete(
        "coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "fixed it"
    )
    assert completed["state"] == "completed"
    assert completed["evidence_test_run_id"] == result["test_run_id"]


def _open_cr_with_a_run(ledger: Ledger, *, run_first: bool) -> tuple[dict, dict, dict]:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    run: dict = {}
    if run_first:
        run = ledger.tests_run(
            "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
        )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    if not run_first:
        run = ledger.tests_run(
            "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
        )
    return coder, cr, run


def _stamp_run(ledger: Ledger, test_run_id: int, created_at: str) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET created_at = ? WHERE test_run_id = ?", (created_at, test_run_id)
        )


def test_cr_complete_takes_a_run_recorded_in_the_millisecond_of_acceptance(
    ledger: Ledger,
) -> None:
    coder, cr, run = _open_cr_with_a_run(ledger, run_first=False)
    _stamp_run(ledger, run["test_run_id"], _cr_row(ledger, cr["cr_id"])["accepted_at"])

    completed = ledger.cr_complete(
        "coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "fixed it"
    )

    assert completed["evidence_test_run_id"] == run["test_run_id"]


def test_cr_complete_refuses_a_run_recorded_before_acceptance_whatever_its_time(
    ledger: Ledger,
) -> None:
    coder, cr, run = _open_cr_with_a_run(ledger, run_first=True)
    assert _cr_row(ledger, cr["cr_id"])["accepted_test_run_id"] == run["test_run_id"]
    _stamp_run(ledger, run["test_run_id"], "2999-01-01T00:00:00.000Z")

    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.cr_complete("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "done")


def test_a_request_accepted_by_an_older_ledger_keeps_the_time_rule(ledger: Ledger) -> None:
    coder, cr, run = _open_cr_with_a_run(ledger, run_first=True)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE change_requests SET accepted_test_run_id = NULL")
    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.cr_complete("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "done")

    _stamp_run(ledger, run["test_run_id"], "2999-01-01T00:00:00.000Z")
    completed = ledger.cr_complete(
        "coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "fixed it"
    )
    assert completed["evidence_test_run_id"] == run["test_run_id"]


def test_test_run_get_returns_a_run_to_a_member_of_the_run_without_its_output(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    result = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )

    row = ledger.test_run_get("lead-p1-module-1", ctx["lead"]["agent_id"], result["test_run_id"])
    assert row["test_run_id"] == result["test_run_id"]
    assert "output" not in row and row["ok"] == result["ok"]
    with pytest.raises(LedgerError, match="no test run"):
        ledger.test_run_get("lead-p1-module-1", ctx["lead"]["agent_id"], result["test_run_id"] + 99)


def test_cr_complete_refuses_a_non_recipient(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    with pytest.raises(LedgerError, match="not the recipient"):
        ledger.cr_complete("mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], "done")


# -- cr_verify ------------------------------------------------------------------------


def _accept_and_complete(ledger: Ledger, coder: dict, cr: dict) -> dict:
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    ledger.tests_run("coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py")
    return ledger.cr_complete("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "fixed it")


def test_cr_verify_refuses_a_non_requester_and_non_ancestor(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)
    with pytest.raises(LedgerError, match="requester"):
        ledger.cr_verify(
            "lead-p1-module-1", ctx["lead"]["agent_id"], cr["cr_id"], True, "looks good"
        )


def test_cr_verify_refuses_before_completed(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    with pytest.raises(LedgerError, match="not completed"):
        ledger.cr_verify("mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], True, "not yet")


def test_cr_verify_failure_reopens_accepted_and_owes_the_recipient(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET session_name = 'host-r1-coder-p1-module-1-good' WHERE agent_id = ?",
            (coder["agent_id"],),
        )
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)
    result = ledger.cr_verify(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], False, "not fixed"
    )
    assert result["state"] == "accepted"
    assert result["verify_notes"] == "not fixed"
    owed = ledger.owed_wakeups(ctx["manager"]["agent_id"])
    assert any(w["reason"] == "cr_verify" for w in owed)


def test_a_failed_verification_needs_new_test_evidence_to_complete_again(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)
    ledger.cr_verify("mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], False, "no")

    with pytest.raises(LedgerError, match="no passing test run"):
        ledger.cr_complete("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "again")

    ledger.tests_run("coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py")
    done = ledger.cr_complete("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], "again")
    assert done["state"] == "completed"


def test_cr_verify_success_marks_verified(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)
    result = ledger.cr_verify(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], True, "confirmed"
    )
    assert result["state"] == "verified"
    assert result["verified_at"] is not None


def test_cr_verify_by_the_nearest_live_ancestor_once_the_requester_has_ended(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    asker = spawn_coder(
        ledger, ctx, "coder-p1-module-1-asker", "pkg/asker.py", "tests/test_asker.py"
    )
    cr = ledger.cr_open(
        "coder-p1-module-1-asker", asker["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)

    ledger.agent_release("lead-p1-module-1", ctx["lead"]["agent_id"], asker["agent_id"])

    result = ledger.cr_verify(
        "lead-p1-module-1", ctx["lead"]["agent_id"], cr["cr_id"], True, "confirmed"
    )
    assert result["state"] == "verified"


# -- cr_list --------------------------------------------------------------------------


def test_cr_list_scopes_to_sender_and_recipient_but_the_oracle_sees_all(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    ledger.cr_open("mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it")

    coder_view = ledger.cr_list("coder-p1-module-1-good", "coder-p1-module-1-good-agent")
    assert len(coder_view) == 1
    manager_view = ledger.cr_list("mgr-p1-phase-1", ctx["manager"]["agent_id"])
    assert len(manager_view) == 1
    lead_view = ledger.cr_list("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert lead_view == []
    oracle_view = ledger.cr_list("oracle", ctx["oracle_id"])
    assert len(oracle_view) == 1

    open_only = ledger.cr_list("oracle", ctx["oracle_id"], state="open")
    assert len(open_only) == 1
    none_left = ledger.cr_list("oracle", ctx["oracle_id"], state="declined")
    assert none_left == []


# -- gates: handoff_submit, approve, phase_update, run_finish -------------------------


def test_handoff_submit_refused_while_an_accepted_cr_is_not_completed(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")

    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    with pytest.raises(LedgerError, match="call cr_complete first"):
        ledger.handoff_submit("coder-p1-module-1-good", coder["agent_id"], file_id, [], [])


def test_handoff_submit_succeeds_once_the_cr_is_completed(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)

    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit("coder-p1-module-1-good", coder["agent_id"], file_id, [], [])
    assert handoff["state"] == "submitted"


def test_approve_refused_while_a_cr_is_open(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit("coder-p1-module-1-good", coder["agent_id"], file_id, [], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])

    ledger.cr_open("mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please also fix y")

    with pytest.raises(LedgerError, match="not verified"):
        ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])


def test_approve_refused_while_a_cr_is_completed_and_succeeds_once_verified(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)

    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit("coder-p1-module-1-good", coder["agent_id"], file_id, [], [])
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])

    with pytest.raises(LedgerError, match="not verified"):
        ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])

    ledger.cr_verify("mgr-p1-phase-1", ctx["manager"]["agent_id"], cr["cr_id"], True, "confirmed")
    approved = ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"])
    assert approved["state"] == "approved"


def test_phase_update_approved_refused_while_a_cr_is_open(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_good(ledger, ctx)
    ledger.cr_open("mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "one more change")
    # The phase is handed up through SQL: this test isolates the approval's own CR check, and
    # the hand-up gates (module review) are not its subject.
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET state = 'handed_up' WHERE phase_id = ?", (ctx["phase_id"],))

    with pytest.raises(LedgerError, match="not verified"):
        ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")


def test_run_finish_refused_while_a_cr_is_open(ledger: Ledger) -> None:
    # Phases are approved through SQL: the module and phase review gates would stop the
    # flow before run_finish, and this test isolates run_finish's own change-request check.
    ctx = bootstrap_module(ledger)
    _approve_good(ledger, ctx)
    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET state = 'approved' WHERE phase_id = ?", (ctx["phase_id"],))
    ledger.agent_release("oracle", ctx["oracle_id"], ctx["manager"]["agent_id"])

    phase2 = ledger.phase_add("oracle", ctx["oracle_id"], "phase-2")
    ledger.phase_update("oracle", ctx["oracle_id"], phase2["phase_id"], "unlocked")
    ledger.brief_create(
        "oracle",
        ctx["oracle_id"],
        "mgr-p2-phase-2",
        "manager",
        "opus",
        "Own phase-2.",
        phase_id=phase2["phase_id"],
    )
    register_agent(ledger, "mgr2-agent", "manager", parent_agent_id=ctx["oracle_id"])
    manager2 = ledger.brief_ack("mgr-p2-phase-2", "mgr2-agent")

    cr = ledger.cr_open("mgr-p2-phase-2", manager2["agent_id"], "pkg/good.py", "one more change")
    assert cr["to_agent_id"] == ctx["oracle_id"]

    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE phases SET state = 'approved' WHERE phase_id = ?", (phase2["phase_id"],)
        )

    with pytest.raises(LedgerError, match="not verified"):
        ledger.run_finish("oracle", ctx["oracle_id"], "success")


# -- change requests whose recipient is released ---------------------------------------


def _accepted_cr_on_a_released_files_lead(ledger: Ledger, ctx: dict) -> tuple[dict, dict]:
    _approve_good(ledger, ctx)
    asker = spawn_coder(
        ledger, ctx, "coder-p1-module-1-asker", "pkg/asker.py", "tests/test_asker.py"
    )
    cr = ledger.cr_open(
        "coder-p1-module-1-asker", asker["agent_id"], "pkg/good.py", "please add validation"
    )
    assert cr["to_agent_id"] == ctx["lead"]["agent_id"]
    ledger.cr_accept("lead-p1-module-1", ctx["lead"]["agent_id"], cr["cr_id"], True, "will do")
    return asker, cr


def _cr_row(ledger: Ledger, cr_id: int) -> sqlite3.Row:
    return ledger.conn.execute("SELECT * FROM change_requests WHERE cr_id = ?", (cr_id,)).fetchone()


def test_agent_release_hands_an_accepted_cr_to_the_nearest_live_ancestor(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _, cr = _accepted_cr_on_a_released_files_lead(ledger, ctx)

    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])

    row = _cr_row(ledger, cr["cr_id"])
    assert row["to_agent_id"] == ctx["manager"]["agent_id"]
    assert row["state"] == "accepted"
    message = ledger.conn.execute(
        "SELECT * FROM messages WHERE to_name = 'mgr-p1-phase-1'"
    ).fetchone()
    assert message["from_name"] == "lead-p1-module-1"
    assert f"change request {cr['cr_id']}" in message["body"]
    assert "cr_complete" in message["body"]


def test_agent_release_hands_an_open_cr_to_the_nearest_live_ancestor(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _approve_good(ledger, ctx)
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "one more change"
    )
    assert cr["to_agent_id"] == ctx["lead"]["agent_id"]

    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])

    assert _cr_row(ledger, cr["cr_id"])["to_agent_id"] == ctx["manager"]["agent_id"]


def test_agent_release_leaves_a_completed_cr_with_its_recipient(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    asker = spawn_coder(
        ledger, ctx, "coder-p1-module-1-asker", "pkg/asker.py", "tests/test_asker.py"
    )
    cr = ledger.cr_open(
        "coder-p1-module-1-asker", asker["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)

    ledger.agent_release("lead-p1-module-1", ctx["lead"]["agent_id"], coder["agent_id"])

    assert _cr_row(ledger, cr["cr_id"])["to_agent_id"] == coder["agent_id"]


def test_an_automatic_release_hands_the_cr_up_too(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit(
        "coder-p1-module-1-good", coder["agent_id"], file_id, ["error paths untested"], []
    )
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.cr_accept("coder-p1-module-1-good", coder["agent_id"], cr["cr_id"], True, "will do")
    _lead_review(ledger, ctx, file_id, handoff["handoff_id"])

    ledger.accept_incomplete(
        "lead-p1-module-1", ctx["lead"]["agent_id"], handoff["handoff_id"], "ships as is"
    )

    assert _cr_row(ledger, cr["cr_id"])["to_agent_id"] == ctx["lead"]["agent_id"]


def test_the_nearest_live_ancestor_completes_a_cr_whose_recipient_ended(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _, cr = _accepted_cr_on_a_released_files_lead(ledger, ctx)
    manager_id = ctx["manager"]["agent_id"]

    with pytest.raises(LedgerError, match="not the recipient"):
        ledger.cr_complete("mgr-p1-phase-1", manager_id, cr["cr_id"], "done for the Lead")

    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET state = 'released', ended_at = '2020-01-01T00:00:00.000Z' "
            "WHERE agent_id = ?",
            (ctx["lead"]["agent_id"],),
        )
    with pytest.raises(LedgerError, match="not the recipient"):
        ledger.cr_complete("oracle", ctx["oracle_id"], cr["cr_id"], "not my chain level")
    with pytest.raises(LedgerError, match="no passing test run or approved handoff"):
        ledger.cr_complete("mgr-p1-phase-1", manager_id, cr["cr_id"], "done for the Lead")

    insert_passing_test_run(ledger, ctx["run_id"], "lead-agent", "file")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET target = 'pkg/good.py', created_at = '2999-01-01T00:00:00.000Z'"
        )
    done = ledger.cr_complete("mgr-p1-phase-1", manager_id, cr["cr_id"], "done for the Lead")
    assert done["state"] == "completed"
    assert done["evidence_test_run_id"] is not None


def test_phase_hand_up_refuses_while_a_cr_in_the_phase_is_accepted(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    _, cr = _accepted_cr_on_a_released_files_lead(ledger, ctx)

    with pytest.raises(
        LedgerError,
        match=rf"accepted and not completed: {cr['cr_id']} \(recipient lead-p1-module-1\)",
    ):
        ledger.phase_update("mgr-p1-phase-1", manager_id, ctx["phase_id"], "handed_up")


def test_the_run_proceeds_after_the_manager_releases_the_lead_holding_an_accepted_cr(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    asker, cr = _accepted_cr_on_a_released_files_lead(ledger, ctx)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET state = 'superseded' WHERE path = 'pkg/asker.py'")
    insert_passing_test_run(ledger, ctx["run_id"], manager_id, "phase")
    ledger.module_review(
        "mgr-p1-phase-1",
        manager_id,
        ctx["module_id"],
        "accepted",
        "ok",
        scores=review_scores(),
    )

    ledger.agent_release("mgr-p1-phase-1", manager_id, ctx["lead"]["agent_id"])

    with pytest.raises(LedgerError, match="accepted and not completed"):
        ledger.phase_update("mgr-p1-phase-1", manager_id, ctx["phase_id"], "handed_up")
    insert_passing_test_run(ledger, ctx["run_id"], "lead-agent", "file")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE test_runs SET target = 'pkg/good.py', created_at = '2999-01-01T00:00:00.000Z' "
            "WHERE scope = 'file'"
        )
    completed = ledger.cr_complete("mgr-p1-phase-1", manager_id, cr["cr_id"], "the file passes")
    assert completed["state"] == "completed"
    ledger.cr_verify("coder-p1-module-1-asker", asker["agent_id"], cr["cr_id"], True, "confirmed")
    ledger.phase_update("mgr-p1-phase-1", manager_id, ctx["phase_id"], "handed_up")
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=review_scores()
    )
    approved = ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")
    assert approved["state"] == "approved"


# -- change requests across a re-claim, and the cr_complete override --------------------


def test_a_reclaim_cannot_depend_on_a_file_that_depends_on_it(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    coder_b = spawn_coder(
        ledger, ctx, "coder-p1-module-1-bb", "pkg/round_improved.py", "tests/test_round_improved.py"
    )
    b_id = _latest_file_id(ledger, "pkg/round_improved.py")
    ledger.claim_file(
        "lead-p1-module-1",
        lead_id,
        "pkg/good.py",
        "tests/test_good.py",
        "coder-p1-module-1-aa",
        [b_id],
    )
    a_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.agent_release("lead-p1-module-1", lead_id, coder_b["agent_id"])
    ledger.release_file("lead-p1-module-1", lead_id, "pkg/round_improved.py")

    # The new claim of B would depend on A, and A depends on B's path, so the claims form a cycle.
    with pytest.raises(LedgerError, match="cycle"):
        ledger.claim_file(
            "lead-p1-module-1",
            lead_id,
            "pkg/round_improved.py",
            "tests/test_round_improved.py",
            "coder-p1-module-1-bb2",
            [a_id],
        )


def _claim(ledger: Ledger, lead_id: str, stem: str, coder: str, depends_on: list[int]) -> int:
    path = f"pkg/{stem}.py"
    ledger.claim_file("lead-p1-module-1", lead_id, path, f"tests/test_{stem}.py", coder, depends_on)
    return _latest_file_id(ledger, path)


def _release(ledger: Ledger, lead_id: str, stem: str) -> None:
    ledger.release_file("lead-p1-module-1", lead_id, f"pkg/{stem}.py")


def test_a_reclaim_cannot_depend_on_its_own_released_claim(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    old_id = _claim(ledger, lead_id, "base", "coder-p1-module-1-bb", [])
    _release(ledger, lead_id, "base")

    with pytest.raises(LedgerError, match="earlier claim of"):
        _claim(ledger, lead_id, "base", "coder-p1-module-1-bb2", [old_id])


def test_a_reclaim_is_refused_for_a_cycle_over_several_files(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    base = _claim(ledger, lead_id, "base", "coder-p1-module-1-bb", [])
    mid = _claim(ledger, lead_id, "mid", "coder-p1-module-1-mm", [base])
    top = _claim(ledger, lead_id, "top", "coder-p1-module-1-tt", [mid])
    _release(ledger, lead_id, "base")

    with pytest.raises(LedgerError, match="cycle"):
        _claim(ledger, lead_id, "base", "coder-p1-module-1-bb2", [top])


def test_a_reclaim_ignores_the_dependencies_of_a_superseded_claim(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    base = _claim(ledger, lead_id, "base", "coder-p1-module-1-bb", [])
    dep = _claim(ledger, lead_id, "dep", "coder-p1-module-1-cc", [base])
    mid = _claim(ledger, lead_id, "mid", "coder-p1-module-1-mm", [dep])
    top = _claim(ledger, lead_id, "top", "coder-p1-module-1-tt", [mid])
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET state = 'approved' WHERE file_id = ?", (top,))
    _release(ledger, lead_id, "mid")
    _claim(ledger, lead_id, "mid", "coder-p1-module-1-mm2", [])
    _release(ledger, lead_id, "base")

    # top still names the superseded mid claim, which no live file builds on.
    _claim(ledger, lead_id, "base", "coder-p1-module-1-bb2", [top])


def test_a_reclaim_carries_the_open_crs_to_the_replacement_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _, cr = _accepted_cr_on_a_released_files_lead(ledger, ctx)
    old_file_id = _cr_row(ledger, cr["cr_id"])["file_id"]

    spawn_coder(ledger, ctx, "coder-p1-module-1-fresh", "pkg/good.py", "tests/test_good.py")

    new_file_id = _latest_file_id(ledger, "pkg/good.py")
    assert new_file_id != old_file_id
    old = ledger.conn.execute("SELECT state FROM files WHERE file_id = ?", (old_file_id,))
    assert old.fetchone()["state"] == "superseded"
    row = _cr_row(ledger, cr["cr_id"])
    assert row["file_id"] == new_file_id
    assert row["state"] == "accepted"


def test_a_reclaim_leaves_a_verified_cr_on_its_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    asker = spawn_coder(
        ledger, ctx, "coder-p1-module-1-asker", "pkg/asker.py", "tests/test_asker.py"
    )
    cr = ledger.cr_open(
        "coder-p1-module-1-asker", asker["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)
    ledger.cr_verify("coder-p1-module-1-asker", asker["agent_id"], cr["cr_id"], True, "ok")
    old_file_id = _cr_row(ledger, cr["cr_id"])["file_id"]
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE files SET released_at = '2020-01-01T00:00:00.000Z' WHERE file_id = ?",
            (old_file_id,),
        )

    spawn_coder(ledger, ctx, "coder-p1-module-1-fresh", "pkg/good.py", "tests/test_good.py")

    assert _cr_row(ledger, cr["cr_id"])["file_id"] == old_file_id


def _grant_cr_override(ledger: Ledger, ctx: dict, rule: str, agent: str, target: str) -> dict:
    return ledger.override_grant(
        "oracle", ctx["oracle_id"], rule, agent, target, "evidence is on a later file"
    )


@pytest.mark.parametrize(
    ("rule", "target"),
    [
        ("cr_complete", "CR {cr_id}"),
        (
            "cr_complete: evidence must be a handoff of the CR's file submitted since acceptance",
            "CR {cr_id} (pkg/good.py, file 1)",
        ),
    ],
)
def test_cr_complete_honors_a_granted_override_once(ledger: Ledger, rule: str, target: str) -> None:
    ctx = bootstrap_module(ledger)
    asker, cr = _accepted_cr_on_a_released_files_lead(ledger, ctx)
    lead_id = ctx["lead"]["agent_id"]
    with pytest.raises(LedgerError, match="no passing test run or approved handoff"):
        ledger.cr_complete("lead-p1-module-1", lead_id, cr["cr_id"], "done")

    _grant_cr_override(ledger, ctx, rule, "mgr-p1-phase-1", target.format(cr_id=cr["cr_id"]))
    _grant_cr_override(ledger, ctx, rule, "lead-p1-module-1", target.format(cr_id=cr["cr_id"] + 9))
    with pytest.raises(LedgerError, match="no passing test run or approved handoff"):
        ledger.cr_complete("lead-p1-module-1", lead_id, cr["cr_id"], "done")

    grant = _grant_cr_override(
        ledger, ctx, rule, "lead-p1-module-1", target.format(cr_id=cr["cr_id"])
    )
    completed = ledger.cr_complete("lead-p1-module-1", lead_id, cr["cr_id"], "done")
    assert completed["state"] == "completed"
    assert completed["evidence_test_run_id"] is None
    assert completed["evidence_handoff_id"] is None
    used = ledger.conn.execute(
        "SELECT used_at FROM overrides WHERE override_id = ?", (grant["override_id"],)
    ).fetchone()
    assert used["used_at"] is not None

    ledger.cr_verify("coder-p1-module-1-asker", asker["agent_id"], cr["cr_id"], False, "again")
    with pytest.raises(LedgerError, match="no passing test run or approved handoff"):
        ledger.cr_complete("lead-p1-module-1", lead_id, cr["cr_id"], "done")


def test_cr_complete_does_not_spend_an_override_when_evidence_exists(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    asker = spawn_coder(
        ledger, ctx, "coder-p1-module-1-asker", "pkg/asker.py", "tests/test_asker.py"
    )
    cr = ledger.cr_open(
        "coder-p1-module-1-asker", asker["agent_id"], "pkg/good.py", "please fix it"
    )
    grant = _grant_cr_override(
        ledger, ctx, "cr_complete", "coder-p1-module-1-good", f"CR {cr['cr_id']}"
    )
    completed = _accept_and_complete(ledger, coder, cr)

    assert completed["evidence_test_run_id"] is not None
    used = ledger.conn.execute(
        "SELECT used_at FROM overrides WHERE override_id = ?", (grant["override_id"],)
    ).fetchone()
    assert used["used_at"] is None


# -- departures --------------------------------------------------------------------------


def _hand_off_with_departure(ledger: Ledger, ctx: dict, body: str = "skipped the retry logic"):
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    file_id = _latest_file_id(ledger, "pkg/good.py")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit(
        "coder-p1-module-1-good", coder["agent_id"], file_id, [], [body]
    )
    departure_id = ledger.conn.execute(
        "SELECT departure_id FROM departures WHERE handoff_id = ?", (handoff["handoff_id"],)
    ).fetchone()["departure_id"]
    return {
        "coder": coder,
        "file_id": file_id,
        "handoff_id": handoff["handoff_id"],
        "departure_id": departure_id,
    }


def _lead_review(ledger: Ledger, ctx: dict, file_id: int, handoff_id: int) -> None:
    ledger.score_record(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "lead",
    )
    ledger.review_compare("lead-p1-module-1", ctx["lead"]["agent_id"], handoff_id)


def _decide(ledger: Ledger, name: str, agent_id: str, departure_id: int, **kwargs) -> dict:
    decision = kwargs.pop("decision", "agree")
    reason = kwargs.pop("reason", f"{name} is fine with it")
    return ledger.departure_decide(name, agent_id, departure_id, decision, reason, **kwargs)


def _agreed_and_approved(ledger: Ledger, ctx: dict) -> dict:
    handed = _hand_off_with_departure(ledger, ctx)
    _lead_review(ledger, ctx, handed["file_id"], handed["handoff_id"])
    _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], handed["departure_id"])
    ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], handed["handoff_id"])
    return handed


def _departure(ledger: Ledger, departure_id: int) -> sqlite3.Row:
    return ledger.conn.execute(
        "SELECT * FROM departures WHERE departure_id = ?", (departure_id,)
    ).fetchone()


def _owed(ledger: Ledger) -> list[tuple[str, str]]:
    return [
        (row["from_agent_id"], row["to_agent_id"])
        for row in ledger.conn.execute(
            "SELECT * FROM wakeups WHERE sent_at IS NULL AND reason = 'departure_decide' "
            "ORDER BY wakeup_id"
        )
    ]


def test_departure_record_by_a_coder_for_its_own_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    file_id = _latest_file_id(ledger, "pkg/good.py")
    departure = ledger.departure_record(
        "coder-p1-module-1-good", coder["agent_id"], "skipped the caching layer for now"
    )
    assert departure["state"] == "open"
    assert departure["level"] == "lead"
    assert departure["kind"] == "departure"
    assert departure["file_id"] == file_id
    assert departure["decisions"] == []


def test_departure_record_by_a_lead_starts_at_the_manager(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    departure = ledger.departure_record(
        "lead-p1-module-1", ctx["lead"]["agent_id"], "one module, two files"
    )
    assert (departure["state"], departure["level"]) == ("open", "manager")


def test_departure_record_refuses_a_coder_for_another_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    spawn_coder(ledger, ctx, "coder-p1-module-1-other", "pkg/other.py", "tests/test_other.py")
    other_file_id = _latest_file_id(ledger, "pkg/other.py")
    with pytest.raises(LedgerError, match="only for its own file"):
        ledger.departure_record(
            "coder-p1-module-1-good", coder["agent_id"], "skipped it", file_id=other_file_id
        )


def test_handoff_submit_creates_linked_departure_rows(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    handed = _hand_off_with_departure(ledger, ctx, "skipped input validation for now")

    rows = ledger.conn.execute(
        "SELECT * FROM departures WHERE handoff_id = ?", (handed["handoff_id"],)
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["body"] == "skipped input validation for now"
    assert (rows[0]["state"], rows[0]["level"]) == ("open", "lead")
    assert rows[0]["file_id"] == handed["file_id"]


def test_handoff_submit_attaches_a_departure_recorded_before_it(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    file_id = _latest_file_id(ledger, "pkg/good.py")
    early = ledger.departure_record("coder-p1-module-1-good", coder["agent_id"], "no retries yet")
    ledger.score_record(
        "coder-p1-module-1-good",
        coder["agent_id"],
        file_id,
        _all_ratings(),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit("coder-p1-module-1-good", coder["agent_id"], file_id, [], [])
    assert _departure(ledger, early["departure_id"])["handoff_id"] == handoff["handoff_id"]


def test_departure_decide_refuses_anyone_but_the_next_level(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    handed = _hand_off_with_departure(ledger, ctx)
    other = spawn_coder(
        ledger, ctx, "coder-p1-module-1-other", "pkg/other.py", "tests/test_other.py"
    )
    departure_id = handed["departure_id"]

    with pytest.raises(LedgerError, match=r"waits on the Lead \(lead-p1-module-1\)"):
        _decide(ledger, "coder-p1-module-1-other", other["agent_id"], departure_id)
    with pytest.raises(LedgerError, match=r"waits on the Lead \(lead-p1-module-1\)"):
        _decide(ledger, "mgr-p1-phase-1", ctx["manager"]["agent_id"], departure_id)
    with pytest.raises(LedgerError, match=r"waits on the Lead \(lead-p1-module-1\)"):
        _decide(ledger, "oracle", ctx["oracle_id"], departure_id)

    _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], departure_id)
    with pytest.raises(LedgerError, match=r"waits on the Manager \(mgr-p1-phase-1\)"):
        _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], departure_id)
    with pytest.raises(LedgerError, match=r"waits on the Manager \(mgr-p1-phase-1\)"):
        _decide(ledger, "oracle", ctx["oracle_id"], departure_id)


def test_departure_decide_agreement_at_every_level_signs_it_off(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    departure_id = _hand_off_with_departure(ledger, ctx)["departure_id"]

    lead = _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], departure_id)
    assert (lead["state"], lead["level"]) == ("lead_agreed", "manager")
    manager = _decide(ledger, "mgr-p1-phase-1", ctx["manager"]["agent_id"], departure_id)
    assert (manager["state"], manager["level"]) == ("manager_agreed", "oracle")
    oracle = _decide(ledger, "oracle", ctx["oracle_id"], departure_id, reason="signed off")
    assert (oracle["state"], oracle["level"]) == ("signed_off", None)
    assert oracle["signed_off_at"] is not None
    assert oracle["next"] is None
    assert [(d["role"], d["agent_name"], d["decision"]) for d in oracle["decisions"]] == [
        ("lead", "lead-p1-module-1", "agree"),
        ("manager", "mgr-p1-phase-1", "agree"),
        ("oracle", "oracle", "agree"),
    ]

    with pytest.raises(LedgerError, match="no decision is pending"):
        _decide(ledger, "oracle", ctx["oracle_id"], departure_id)


def test_departure_decide_needs_a_reason_and_a_pushback_needs_a_solution(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    departure_id = _hand_off_with_departure(ledger, ctx)["departure_id"]
    with pytest.raises(LedgerError, match="non-empty reason"):
        _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], departure_id, reason=" ")
    with pytest.raises(LedgerError, match="needs a suggested solution"):
        _decide(
            ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], departure_id, decision="push_back"
        )
    with pytest.raises(LedgerError, match="unknown decision"):
        _decide(
            ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], departure_id, decision="accepted"
        )


def test_a_lead_pushback_is_a_return_and_the_approved_rework_marks_it_reworked(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    handed = _hand_off_with_departure(ledger, ctx)
    _lead_review(ledger, ctx, handed["file_id"], handed["handoff_id"])

    with pytest.raises(LedgerError, match="decide each with departure_decide"):
        ledger.approve("lead-p1-module-1", lead_id, handed["handoff_id"])
    with pytest.raises(LedgerError, match="decide each with departure_decide"):
        ledger.return_work("lead-p1-module-1", lead_id, handed["handoff_id"], ["retry"], [])

    pushed = _decide(
        ledger,
        "lead-p1-module-1",
        lead_id,
        handed["departure_id"],
        decision="push_back",
        solution="add the retry logic",
    )
    assert pushed["state"] == "pushed_back"
    assert pushed["next"] is None
    with pytest.raises(LedgerError, match="call return_work"):
        ledger.approve("lead-p1-module-1", lead_id, handed["handoff_id"])

    ledger.return_work(
        "lead-p1-module-1", lead_id, handed["handoff_id"], ["add the retry logic"], []
    )
    coder = handed["coder"]
    ledger.brief_read(coder["agent_id"], "coder-p1-module-1-good")
    again = ledger.handoff_submit(
        "coder-p1-module-1-good", coder["agent_id"], handed["file_id"], [], []
    )
    _lead_review(ledger, ctx, handed["file_id"], again["handoff_id"])
    ledger.attempt_record("lead-p1-module-1", lead_id, handed["file_id"])
    ledger.approve("lead-p1-module-1", lead_id, again["handoff_id"])

    row = _departure(ledger, handed["departure_id"])
    assert row["state"] == "reworked"
    assert row["reworked_by_handoff_id"] == again["handoff_id"]


def test_a_manager_pushback_reopens_the_approved_file_for_the_same_agents(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = bootstrap_module(ledger)
    manager_id, lead_id = ctx["manager"]["agent_id"], ctx["lead"]["agent_id"]
    handed = _agreed_and_approved(ledger, ctx)
    coder_id = handed["coder"]["agent_id"]
    for agent_id, name in (
        (lead_id, "host-r1-lead-p1-module-1"),
        (coder_id, "host-r1-coder-p1-module-1-good"),
    ):
        as_session(ledger, agent_id, name)
    ledger.agent_release("mgr-p1-phase-1", manager_id, lead_id)

    pushed = _decide(
        ledger,
        "mgr-p1-phase-1",
        manager_id,
        handed["departure_id"],
        decision="push_back",
        reason="the retries belong in this file",
        solution="add a bounded retry around the call",
    )
    assert pushed["state"] == "pushed_back"
    assert pushed["next"] == 'agent_resume(target_name="lead-p1-module-1")'

    file_row = ledger.conn.execute(
        "SELECT * FROM files WHERE file_id = ?", (handed["file_id"],)
    ).fetchone()
    assert (file_row["state"], file_row["released_at"]) == ("returned", None)
    assert ledger.who_owns("pkg/good.py")["owner"] == "coder-p1-module-1-good"
    for agent_id in (lead_id, coder_id):
        agent = ledger.conn.execute(
            "SELECT * FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        assert (agent["state"], agent["ended_at"]) == ("idle", None)
    assert _owed(ledger) == [(manager_id, lead_id), (lead_id, coder_id)]
    module = ledger.conn.execute(
        "SELECT state FROM modules WHERE module_id = ?", (ctx["module_id"],)
    ).fetchone()
    assert module["state"] == "returned"
    attempt = ledger.conn.execute(
        "SELECT * FROM attempts WHERE file_id = ? ORDER BY attempt_id DESC LIMIT 1",
        (handed["file_id"],),
    ).fetchone()
    assert "add a bounded retry around the call" in attempt["issue_ids_json"]
    for name in ("lead-p1-module-1", "coder-p1-module-1-good"):
        inbox = ledger.conn.execute(
            "SELECT body FROM messages WHERE to_name = ?", (name,)
        ).fetchall()
        assert any(
            "pushed back by mgr-p1-phase-1" in m["body"]
            and "Reason: the retries belong in this file" in m["body"]
            and "Solution: add a bounded retry around the call" in m["body"]
            for m in inbox
        )

    resumed: list[list[str]] = []
    back = {"id": lead_id[:8], "sessionId": lead_id, "name": "host-r1-lead-p1-module-1"}

    def fake_run(args: list[str], cwd: Path | None = None) -> str:
        del cwd
        resumed.append(args)
        if args[:2] == ["agents", "--json"]:
            came_back = any(a[0] == "--resume" for a in resumed)
            return json.dumps([back | {"kind": "background"}] if came_back else [])
        return f"backgrounded · {lead_id[:8]} · lead\n"

    monkeypatch.setattr(sessions, "_run", fake_run)
    ledger.agent_resume("mgr-p1-phase-1", manager_id, "lead-p1-module-1")
    assert ["--resume", lead_id] == next(a for a in resumed if a[0] == "--resume")[:2]
    assert _owed(ledger) == [(lead_id, coder_id)]

    again = ledger.handoff_submit("coder-p1-module-1-good", coder_id, handed["file_id"], [], [])
    _lead_review(ledger, ctx, handed["file_id"], again["handoff_id"])
    ledger.attempt_record("lead-p1-module-1", lead_id, handed["file_id"])
    ledger.approve("lead-p1-module-1", lead_id, again["handoff_id"])
    assert _departure(ledger, handed["departure_id"])["state"] == "reworked"
    insert_passing_test_run(ledger, 1, manager_id, "phase")
    reviewed = ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=review_scores()
    )
    assert reviewed["outcome"] == "accepted"


def test_a_manager_pushback_returns_a_handoff_the_lead_has_not_approved(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    handed = _hand_off_with_departure(ledger, ctx)
    coder_id = handed["coder"]["agent_id"]
    as_session(ledger, lead_id, "host-r1-lead-p1-module-1")
    as_session(ledger, coder_id, "host-r1-coder-p1-module-1-good")
    _lead_review(ledger, ctx, handed["file_id"], handed["handoff_id"])
    _decide(ledger, "lead-p1-module-1", lead_id, handed["departure_id"])

    pushed = _decide(
        ledger,
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        handed["departure_id"],
        decision="push_back",
        solution="add the retry logic",
    )
    assert pushed["next"] == 'agent_resume(target_name="lead-p1-module-1")'
    handoff = ledger.conn.execute(
        "SELECT state FROM handoffs WHERE handoff_id = ?", (handed["handoff_id"],)
    ).fetchone()
    assert handoff["state"] == "returned"
    file_state = ledger.conn.execute(
        "SELECT state FROM files WHERE file_id = ?", (handed["file_id"],)
    ).fetchone()["state"]
    assert file_state == "returned"
    coder = ledger.conn.execute("SELECT state FROM agents WHERE agent_id = ?", (coder_id,))
    assert coder.fetchone()["state"] == "idle"
    assert _owed(ledger) == [(ctx["manager"]["agent_id"], lead_id), (lead_id, coder_id)]
    with pytest.raises(LedgerError, match="is returned"):
        ledger.approve("lead-p1-module-1", lead_id, handed["handoff_id"])


def test_a_pushback_refuses_to_reopen_a_path_another_claim_holds(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    handed = _agreed_and_approved(ledger, ctx)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "pkg/good.py",
        "tests/test_good.py",
        "coder-p1-module-1-next",
    )
    with pytest.raises(LedgerError, match="superseded by a later claim"):
        _decide(
            ledger,
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            handed["departure_id"],
            decision="push_back",
            solution="add the retry logic",
        )
    assert _departure(ledger, handed["departure_id"])["state"] == "lead_agreed"


def test_an_oracle_pushback_resumes_the_chain_down_to_the_coder(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id, lead_id = ctx["manager"]["agent_id"], ctx["lead"]["agent_id"]
    handed = _agreed_and_approved(ledger, ctx)
    coder_id = handed["coder"]["agent_id"]
    for agent_id, name in (
        (manager_id, "host-r1-mgr-p1-phase-1"),
        (lead_id, "host-r1-lead-p1-module-1"),
        (coder_id, "host-r1-coder-p1-module-1-good"),
    ):
        as_session(ledger, agent_id, name)
    _decide(ledger, "mgr-p1-phase-1", manager_id, handed["departure_id"])
    insert_passing_test_run(ledger, 1, manager_id, "phase")
    ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=review_scores()
    )
    ledger.agent_release("mgr-p1-phase-1", manager_id, lead_id)
    ledger.phase_update("mgr-p1-phase-1", manager_id, ctx["phase_id"], "handed_up")

    pushed = _decide(
        ledger,
        "oracle",
        ctx["oracle_id"],
        handed["departure_id"],
        decision="push_back",
        reason="the guideline holds here",
        solution="add the retry logic",
    )
    assert pushed["next"] == 'agent_resume(target_name="mgr-p1-phase-1")'
    assert _owed(ledger) == [
        (ctx["oracle_id"], manager_id),
        (manager_id, lead_id),
        (lead_id, coder_id),
    ]
    phase = ledger.conn.execute(
        "SELECT state FROM phases WHERE phase_id = ?", (ctx["phase_id"],)
    ).fetchone()
    assert phase["state"] == "working"
    live = {
        row["agent_id"]
        for row in ledger.conn.execute("SELECT agent_id FROM agents WHERE ended_at IS NULL")
    }
    assert {manager_id, lead_id, coder_id} <= live
    assert ledger.who_owns("pkg/good.py")["owner"] == "coder-p1-module-1-good"
    assert [d["role"] for d in pushed["decisions"]] == ["lead", "manager", "oracle"]


def test_module_review_refuses_while_a_departure_waits_on_the_manager(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    handed = _agreed_and_approved(ledger, ctx)
    insert_passing_test_run(ledger, 1, manager_id, "phase")

    with pytest.raises(
        LedgerError,
        match=rf"departure\(s\) \[{handed['departure_id']}\] in the module are not decided.*"
        r"waits on the Manager \(mgr-p1-phase-1\)",
    ):
        ledger.module_review("mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok")

    _decide(ledger, "mgr-p1-phase-1", manager_id, handed["departure_id"])
    reviewed = ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=review_scores()
    )
    assert reviewed["outcome"] == "accepted"


def test_phase_review_refuses_until_the_oracle_signs_the_departure_off(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    handed = _agreed_and_approved(ledger, ctx)
    _decide(ledger, "mgr-p1-phase-1", manager_id, handed["departure_id"])
    insert_passing_test_run(ledger, 1, manager_id, "phase")
    ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=review_scores()
    )
    ledger.agent_release("mgr-p1-phase-1", manager_id, ctx["lead"]["agent_id"])
    ledger.phase_update("mgr-p1-phase-1", manager_id, ctx["phase_id"], "handed_up")
    insert_passing_test_run(ledger, 1, ctx["oracle_id"], "full")

    with pytest.raises(
        LedgerError, match=r"not signed off by the Oracle.*waits on the Oracle \(oracle\)"
    ):
        ledger.phase_review("oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok")

    _decide(ledger, "oracle", ctx["oracle_id"], handed["departure_id"])
    reviewed = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=review_scores()
    )
    assert reviewed["outcome"] == "accepted"


def test_run_finish_refused_while_a_departure_is_not_signed_off(ledger: Ledger) -> None:
    # The phase is approved through SQL: this test isolates run_finish's own departure check.
    ctx = bootstrap_module(ledger)
    handed = _agreed_and_approved(ledger, ctx)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET state = 'approved' WHERE phase_id = ?", (ctx["phase_id"],))

    with pytest.raises(
        LedgerError,
        match=rf"departure\(s\) \[{handed['departure_id']}\] are not signed off or reworked",
    ):
        ledger.run_finish("oracle", ctx["oracle_id"], "success")


# -- superseded handoffs ---------------------------------------------------------------


def _hand_off_again(ledger: Ledger, handed: dict, departures: list[str]) -> dict:
    return ledger.handoff_submit(
        "coder-p1-module-1-good", handed["coder"]["agent_id"], handed["file_id"], [], departures
    )


def _handoff_row(ledger: Ledger, handoff_id: int) -> sqlite3.Row:
    return ledger.conn.execute(
        "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
    ).fetchone()


def test_handoff_submit_supersedes_the_files_earlier_submitted_handoff(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx)

    second = _hand_off_again(ledger, first, [])

    assert _handoff_row(ledger, first["handoff_id"])["state"] == "superseded"
    assert _handoff_row(ledger, second["handoff_id"])["state"] == "submitted"
    assert second["superseded_handoff_ids"] == [first["handoff_id"]]


def test_handoff_submit_leaves_a_decided_handoff_alone(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx)
    _lead_review(ledger, ctx, first["file_id"], first["handoff_id"])
    _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], first["departure_id"])
    ledger.return_work(
        "lead-p1-module-1", ctx["lead"]["agent_id"], first["handoff_id"], ["fix it"], []
    )
    ledger.brief_read(first["coder"]["agent_id"], "coder-p1-module-1-good")

    second = _hand_off_again(ledger, first, [])

    assert _handoff_row(ledger, first["handoff_id"])["state"] == "returned"
    assert "superseded_handoff_ids" not in second


def test_handoff_submit_closes_the_superseded_handoffs_open_departures(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx, "skipped the retry logic")
    other_id = ledger.departure_record(
        "coder-p1-module-1-good", first["coder"]["agent_id"], "no caching"
    )["departure_id"]
    _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], other_id)

    second = _hand_off_again(ledger, first, ["no timeouts"])

    closed = _departure(ledger, first["departure_id"])
    assert (closed["state"], closed["level"]) == ("superseded", None)
    assert f"Handoff {second['handoff_id']}" in closed["decision_reason"]
    assert closed["decided_at"] is not None
    assert second["superseded_departures"] == [
        {"departure_id": first["departure_id"], "body": "skipped the retry logic"}
    ]
    assert "departure_record" in second["superseded_departures_note"]
    assert _departure(ledger, other_id)["state"] == "lead_agreed"
    fresh = ledger.conn.execute(
        "SELECT * FROM departures WHERE handoff_id = ?", (second["handoff_id"],)
    ).fetchall()
    assert [(row["body"], row["state"]) for row in fresh] == [("no timeouts", "open")]


def test_a_departure_recorded_again_after_the_supersede_joins_the_new_handoff(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx)
    second = _hand_off_again(ledger, first, [])

    again = ledger.departure_record(
        "coder-p1-module-1-good", first["coder"]["agent_id"], "skipped the retry logic"
    )

    assert again["handoff_id"] == second["handoff_id"]
    assert again["state"] == "open"


def test_departure_decide_refuses_a_superseded_departure(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx)
    _hand_off_again(ledger, first, [])

    with pytest.raises(LedgerError, match="is superseded; no decision is pending"):
        _decide(ledger, "lead-p1-module-1", ctx["lead"]["agent_id"], first["departure_id"])


def test_the_lead_cannot_review_a_superseded_handoff(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx)
    _hand_off_again(ledger, first, [])
    lead_id = ctx["lead"]["agent_id"]

    for call in (
        lambda: ledger.review_compare("lead-p1-module-1", lead_id, first["handoff_id"]),
        lambda: ledger.approve("lead-p1-module-1", lead_id, first["handoff_id"]),
        lambda: ledger.return_work("lead-p1-module-1", lead_id, first["handoff_id"], ["x"], []),
        lambda: ledger.accept_incomplete(
            "lead-p1-module-1", lead_id, first["handoff_id"], "stops short"
        ),
    ):
        with pytest.raises(LedgerError, match="superseded by a later handoff"):
            call()


def _approve_replacement_handoff(ledger: Ledger, ctx: dict) -> None:
    first = _hand_off_with_departure(ledger, ctx)
    second = _hand_off_again(ledger, first, [])
    _lead_review(ledger, ctx, first["file_id"], second["handoff_id"])
    ledger.approve("lead-p1-module-1", ctx["lead"]["agent_id"], second["handoff_id"])


def test_module_review_ignores_a_superseded_departure(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    _approve_replacement_handoff(ledger, ctx)
    insert_passing_test_run(ledger, 1, manager_id, "phase")

    reviewed = ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=review_scores()
    )

    assert reviewed["outcome"] == "accepted"


def test_phase_review_and_run_finish_ignore_a_superseded_departure(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    manager_id = ctx["manager"]["agent_id"]
    _approve_replacement_handoff(ledger, ctx)
    insert_passing_test_run(ledger, 1, manager_id, "phase")
    ledger.module_review(
        "mgr-p1-phase-1", manager_id, ctx["module_id"], "accepted", "ok", scores=review_scores()
    )
    ledger.agent_release("mgr-p1-phase-1", manager_id, ctx["lead"]["agent_id"])
    ledger.phase_update("mgr-p1-phase-1", manager_id, ctx["phase_id"], "handed_up")
    insert_passing_test_run(ledger, 1, ctx["oracle_id"], "full")

    reviewed = ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ok", scores=review_scores()
    )

    assert reviewed["outcome"] == "accepted"
    ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")
    assert ledger.run_finish("oracle", ctx["oracle_id"], "success")["state"] == "finished"


def test_write_report_marks_a_superseded_departure(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = _hand_off_with_departure(ledger, ctx, "skipped the retry logic")
    second = _hand_off_again(ledger, first, [])

    report = ledger.report_build("oracle", ctx["oracle_id"])["text"]

    assert f"Departure #{first['departure_id']}" in report
    assert f"Final state: superseded: Handoff {second['handoff_id']} replaced" in report


# -- shortfalls -----------------------------------------------------------------------


def test_shortfall_record_needs_no_decision(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    shortfall = ledger.shortfall_record(
        "coder-p1-module-1-good", coder["agent_id"], "works, but a cleaner API is possible"
    )
    assert shortfall["kind"] == "shortfall"
    assert shortfall["state"] == "recorded"

    manager_shortfall = ledger.shortfall_record(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "phase finished but slower than hoped"
    )
    assert manager_shortfall["state"] == "recorded"


# -- report ---------------------------------------------------------------------------


def test_write_report_lists_departures_shortfalls_and_change_requests(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    handed = _agreed_and_approved(ledger, ctx)
    _decide(
        ledger,
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        handed["departure_id"],
        decision="push_back",
        reason="retries are in the guidelines",
        solution="add the retry logic",
    )
    ledger.shortfall_record(
        "lead-p1-module-1", ctx["lead"]["agent_id"], "module works, could be tidier"
    )
    cr = ledger.cr_open("mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "one change")

    run_id = ledger.conn.execute("SELECT run_id FROM runs LIMIT 1").fetchone()["run_id"]
    report = ledger.write_report(run_id)
    text = report["text"]

    assert "## Departures" in text
    assert (
        f"- Departure #{handed['departure_id']} on pkg/good.py, "
        "recorded by coder-p1-module-1-good: skipped the retry logic"
    ) in text
    assert "  - lead lead-p1-module-1 agreed: lead-p1-module-1 is fine with it" in text
    assert (
        "  - manager mgr-p1-phase-1 pushed back: retries are in the guidelines -- "
        "solution: add the retry logic"
    ) in text
    assert "  - Final state: pushed_back" in text
    assert "## Shortfalls" in text
    assert "module works, could be tidier" in text
    assert "## Change requests" in text
    assert f"CR #{cr['cr_id']} for pkg/good.py (open), from mgr-p1-phase-1 to" in text


# -- wake lines -------------------------------------------------------------------------


def test_wake_lines_name_an_idle_recipient_of_an_open_cr(ledger: Ledger) -> None:
    from swarm_ledger.hooks.events import _wake_lines

    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET session_name = 'host-r1-coder-p1-module-1-good' WHERE agent_id = ?",
            (coder["agent_id"],),
        )
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    ledger.agent_idle(coder["agent_id"], "stop")

    run_id = ledger.conn.execute("SELECT run_id FROM runs LIMIT 1").fetchone()["run_id"]
    live = [
        dict(row)
        for row in ledger.conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL AND role IN "
            "('manager', 'lead', 'coder')",
            (run_id,),
        )
    ]
    lines = _wake_lines(ledger, run_id, live)
    assert any(
        f"change request {cr['cr_id']}" in line and "coder-p1-module-1-good" in line
        for line in lines
    )


def test_wake_lines_name_an_idle_verifier_of_a_completed_cr(ledger: Ledger) -> None:
    from swarm_ledger.hooks.events import _wake_lines

    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    cr = ledger.cr_open(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "pkg/good.py", "please fix it"
    )
    _accept_and_complete(ledger, coder, cr)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET session_name = 'host-r1-mgr-1' WHERE agent_id = ?",
            (ctx["manager"]["agent_id"],),
        )
    ledger.agent_idle(ctx["manager"]["agent_id"], "stop")

    run_id = ledger.conn.execute("SELECT run_id FROM runs LIMIT 1").fetchone()["run_id"]
    live = [
        dict(row)
        for row in ledger.conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL AND role IN "
            "('manager', 'lead', 'coder')",
            (run_id,),
        )
    ]
    lines = _wake_lines(ledger, run_id, live)
    assert any(
        f"change request {cr['cr_id']}" in line and "mgr-p1-phase-1" in line and "verify" in line
        for line in lines
    )


def _git_repo(root: Path) -> None:
    for args in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A"],
        ["-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def test_tests_run_reuses_a_passing_run_on_an_unchanged_tree(ledger: Ledger, host: Path) -> None:
    _git_repo(host)
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")

    first = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )
    second = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )

    assert first["reused"] is False and first["ok"] is True
    assert second["reused"] is True
    assert second["reused_from"] == first["test_run_id"]
    assert second["test_run_id"] != first["test_run_id"]
    assert (second["passed"], second["duration_ms"]) == (first["passed"], 0)

    forced = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py", force=True
    )
    assert forced["reused"] is False


def test_tests_run_runs_again_after_a_file_changes(ledger: Ledger, host: Path) -> None:
    _git_repo(host)
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    ledger.tests_run("coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py")

    (host / "pkg" / "good.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
    changed = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )

    assert changed["reused"] is False


def _coder_with_deps(
    ledger: Ledger, ctx: dict, name: str, path: str, test_path: str | None, deps: list[int]
) -> dict:
    claimed = ledger.claim_file(
        "lead-p1-module-1", ctx["lead"]["agent_id"], path, test_path, name, depends_on=deps
    )
    ledger.brief_create(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        name,
        "coder",
        "sonnet",
        "Implement it.",
        module_id=ctx["module_id"],
        file_id=claimed["file_id"],
        contract="BASE: int",
    )
    register_agent(ledger, f"{name}-agent", "coder", parent_agent_id=ctx["lead"]["agent_id"])
    return ledger.brief_ack(name, f"{name}-agent")


def test_a_file_run_is_reused_while_other_coders_edit_their_files(
    ledger: Ledger, host: Path
) -> None:
    (host / "README.md").write_text("tracked\n", encoding="utf-8")
    _git_repo(host)
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-good", "pkg/good.py", "tests/test_good.py")
    other = spawn_coder(ledger, ctx, "coder-p1-module-1-other", "pkg/other.py", None)
    assert other["file_id"]
    first = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )

    (host / "pkg" / "other.py").write_text("VALUE = 2\n", encoding="utf-8")
    (host / "README.md").write_text("edited by another phase\n", encoding="utf-8")
    again = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )

    assert first["ok"] is True
    assert again["reused"] is True
    assert again["reused_from"] == first["test_run_id"]


def test_a_file_run_runs_again_after_a_file_it_depends_on_changes(
    ledger: Ledger, host: Path
) -> None:
    _git_repo(host)
    ctx = bootstrap_module(ledger)
    base = _coder_with_deps(ledger, ctx, "coder-p1-module-1-base", "pkg/base.py", None, [])
    coder = _coder_with_deps(
        ledger,
        ctx,
        "coder-p1-module-1-good",
        "pkg/good.py",
        "tests/test_good.py",
        [base["file_id"]],
    )
    ledger.tests_run("coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py")

    (host / "pkg" / "base.py").write_text("BASE = 3\n", encoding="utf-8")
    changed = ledger.tests_run(
        "coder-p1-module-1-good", coder["agent_id"], "file", "tests/test_good.py"
    )

    assert changed["reused"] is False
