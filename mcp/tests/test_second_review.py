from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from helpers import (
    all_applicable,
    all_ratings,
    as_session,
    bootstrap_module,
    file_id_for,
    register_agent,
    spawn_coder,
    write_settings,
)
from test_handoff import host  # noqa: F401

from swarm_ledger.db import connect
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.second_review import weakened_test
from swarm_ledger.settings import load_settings

pytestmark = pytest.mark.usefixtures("claude_sessions", "kg_root")

AUTHOR = "coder-p1-module-1-good"
REVIEWER = "coder-p1-module-1-good-review"
LEAD = "lead-p1-module-1"
SOURCE = "pkg/good.py"
TESTS = "tests/test_good.py"


def _use_coder_review(root: Path) -> None:
    path = root / ".claude" / "sentinel-swarm.local.md"
    text = path.read_text(encoding="utf-8")
    assert "\nreview: lead\n" in text
    write_settings(root, text.replace("\nreview: lead\n", "\nreview: coder\n"))


@pytest.fixture
def coder_host(host: Path) -> Path:  # noqa: F811
    _use_coder_review(host)
    return host


@pytest.fixture
def ledger(coder_host: Path) -> Ledger:
    return Ledger(coder_host, db_path=coder_host / ".sentinel-swarm" / "ledger.db")


def _author_handoff(
    ledger: Ledger,
    departures: list[str] | None = None,
    self_ratings: list[dict] | None = None,
) -> tuple[dict, dict, int]:
    ctx = bootstrap_module(ledger)
    as_session(ledger, ctx["lead"]["agent_id"], "lead-session")
    coder = spawn_coder(ledger, ctx, AUTHOR, SOURCE, TESTS)
    file_id = file_id_for(ledger, SOURCE)
    ledger.score_record(
        AUTHOR,
        coder["agent_id"],
        file_id,
        self_ratings or all_ratings(10),
        all_applicable(),
        "self",
    )
    handoff = ledger.handoff_submit(AUTHOR, coder["agent_id"], file_id, [], departures or [])
    ctx["author"] = coder
    return ctx, handoff, file_id


def _brief_review(
    ledger: Ledger, ctx: dict, file_id: int, name: str = REVIEWER, reason: str | None = None
) -> dict:
    return ledger.brief_create(
        LEAD,
        ctx["lead"]["agent_id"],
        name,
        "coder",
        "sonnet",
        "",
        file_id=file_id,
        kind="review",
        reason=reason,
    )


def _start_reviewer(ledger: Ledger, ctx: dict, name: str = REVIEWER) -> str:
    agent_id = f"{name}-agent"
    register_agent(ledger, agent_id, "coder", parent_agent_id=ctx["lead"]["agent_id"])
    ledger.brief_ack(name, agent_id)
    ledger.brief_read(agent_id, name)
    return agent_id


def _review(ledger: Ledger, departures: list[str] | None = None) -> tuple[dict, dict, int, str]:
    ctx, handoff, file_id = _author_handoff(ledger, departures)
    _brief_review(ledger, ctx, file_id)
    return ctx, handoff, file_id, _start_reviewer(ledger, ctx)


def _marks(ledger: Ledger, unmet: tuple[int, ...] = ()) -> list[dict]:
    wanted = ledger.brief_get(REVIEWER, REVIEWER)["requirements"]
    return [
        {"id": r["id"], "met": False, "file": SOURCE, "line": 1}
        if r["id"] in unmet
        else {"id": r["id"], "met": True}
        for r in wanted
    ]


def _no_change(ledger: Ledger, **extra: object) -> dict:
    return {
        "result": "no change",
        "marks": _marks(ledger),
        "ratings": all_ratings(10),
        "applicable": all_applicable(),
        **extra,
    }


def _submit(ledger: Ledger, agent_id: str, file_id: int, review: dict, name: str = REVIEWER):
    return ledger.handoff_submit(name, agent_id, file_id, [], [], review=review)


def _edit(ledger: Ledger, rel: str, old: str, new: str) -> None:
    path = ledger.repo_root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")


def _add_test(ledger: Ledger) -> None:
    path = ledger.repo_root / TESTS
    path.write_text(
        path.read_text(encoding="utf-8") + "\n\ndef test_add_zero():\n    assert add(0, 0) == 0\n",
        encoding="utf-8",
        newline="\n",
    )


def _fix(ledger: Ledger, agent_id: str, file_id: int) -> None:
    _add_test(ledger)
    ledger.graph_upsert(
        REVIEWER, agent_id, [{"id": "swarmtest_good", "anchors": [f"{SOURCE}#add"]}]
    )
    ledger.score_record(REVIEWER, agent_id, file_id, all_ratings(10), all_applicable(), "self")


def test_review_setting_defaults_to_lead_and_ignores_unknown_values(host: Path) -> None:  # noqa: F811
    assert load_settings(host).review == "lead"
    _use_coder_review(host)
    assert load_settings(host).review == "coder"
    path = host / ".claude" / "sentinel-swarm.local.md"
    write_settings(host, path.read_text(encoding="utf-8").replace("review: coder", "review: x"))
    assert load_settings(host).review == "lead"


def test_lead_mode_refuses_a_review_brief(host: Path) -> None:  # noqa: F811
    ledger = Ledger(host, db_path=host / ".sentinel-swarm" / "ledger.db")
    ctx, handoff, file_id = _author_handoff(ledger)
    assert "brief_create" not in str(
        ledger.conn.execute("SELECT pointer FROM wakeups ORDER BY wakeup_id DESC").fetchone()[0]
    )
    with pytest.raises(LedgerError, match="review: coder"):
        _brief_review(ledger, ctx, file_id)
    assert "review_note" not in ledger.brief_get(AUTHOR, AUTHOR)


def test_the_handoff_wake_up_asks_the_lead_for_a_review_brief(ledger: Ledger) -> None:
    _author_handoff(ledger)
    pointer = ledger.conn.execute("SELECT pointer FROM wakeups ORDER BY wakeup_id DESC").fetchone()
    assert "kind='review'" in pointer[0]
    assert "no code comment" in ledger.brief_get(AUTHOR, AUTHOR)["review_note"]


def test_the_review_brief_lists_the_original_requirements_and_ends_the_author(
    ledger: Ledger,
) -> None:
    ctx, _, file_id = _author_handoff(ledger)
    ledger.conn.execute(
        "UPDATE briefs SET body = ?, contract = ? WHERE child_name = ?",
        ("# Goal\n- adds two numbers\n\n2. tests cover zero", "add(a, b) -> int", AUTHOR),
    )
    _brief_review(ledger, ctx, file_id)

    brief = ledger.brief_get(REVIEWER, REVIEWER)

    assert brief["requirements"] == [
        {"id": 1, "text": "adds two numbers"},
        {"id": 2, "text": "tests cover zero"},
        {"id": 3, "text": "Contract: add(a, b) -> int"},
    ]
    assert (brief["path"], brief["test_path"]) == (SOURCE, TESTS)
    assert "not met" in brief["body"]
    ended = ledger.conn.execute(
        "SELECT ended_at FROM agents WHERE agent_id = ?", (ctx["author"]["agent_id"],)
    ).fetchone()
    assert ended["ended_at"] is not None
    assert ledger.who_owns(SOURCE)["owner"] == REVIEWER


def test_the_write_gate_moves_from_the_author_to_the_reviewer(ledger: Ledger) -> None:
    ctx, _, _, agent_id = _review(ledger)
    write = {
        "agent_type": "swarm-coder",
        "tool_input": {"file_path": str(ledger.repo_root / SOURCE)},
    }

    allowed = events.handle_pre_write(ledger, write | {"session_id": agent_id})
    refused = events.handle_pre_write(ledger, write | {"session_id": ctx["author"]["agent_id"]})

    assert allowed is None
    assert refused is not None


def test_the_review_brief_takes_no_body(ledger: Ledger) -> None:
    ctx, _, file_id = _author_handoff(ledger)
    with pytest.raises(LedgerError, match="takes no body"):
        ledger.brief_create(
            LEAD,
            ctx["lead"]["agent_id"],
            REVIEWER,
            "coder",
            "sonnet",
            "Note from the author.",
            file_id=file_id,
            kind="review",
        )


def test_the_author_cannot_review_its_own_file(ledger: Ledger) -> None:
    ctx, _, file_id = _author_handoff(ledger)
    with pytest.raises(LedgerError, match="live agent"):
        _brief_review(ledger, ctx, file_id, name=AUTHOR)
    ledger.agent_release(LEAD, ctx["lead"]["agent_id"], ctx["author"]["agent_id"])
    with pytest.raises(LedgerError, match="wrote"):
        _brief_review(ledger, ctx, file_id, name=AUTHOR)


def test_a_file_without_tests_keeps_the_lead_review(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    (ledger.repo_root / "notes.txt").write_text("x\n", encoding="utf-8")
    coder = spawn_coder(ledger, ctx, "coder-p1-module-1-notes", "notes.txt", None)
    file_id = file_id_for(ledger, "notes.txt")
    ledger.graph_upsert(
        "coder-p1-module-1-notes",
        coder["agent_id"],
        [{"id": "notes", "kind": "doc", "description": "Notes.", "anchors": ["notes.txt"]}],
    )
    ledger.score_record(
        "coder-p1-module-1-notes",
        coder["agent_id"],
        file_id,
        all_ratings(10),
        all_applicable(),
        "self",
    )
    ledger.handoff_submit("coder-p1-module-1-notes", coder["agent_id"], file_id, [], [])
    with pytest.raises(LedgerError, match="no test run"):
        _brief_review(ledger, ctx, file_id, name="coder-p1-module-1-notes-review")


def test_open_departures_are_decided_before_a_review(ledger: Ledger) -> None:
    ctx, _, file_id = _author_handoff(ledger, departures=["skips the naming rule"])
    with pytest.raises(LedgerError, match="departure_decide"):
        _brief_review(ledger, ctx, file_id)


def test_the_lead_cannot_decide_while_the_review_runs(ledger: Ledger) -> None:
    ctx, handoff, file_id, _ = _review(ledger)
    with pytest.raises(LedgerError, match="review of this handoff is running"):
        ledger.return_work(LEAD, ctx["lead"]["agent_id"], handoff["handoff_id"], ["x"], [])


def test_the_reviewer_does_not_see_the_authors_self_review_issues(ledger: Ledger) -> None:
    ctx, _, file_id = _author_handoff(
        ledger, self_ratings=all_ratings(10, overrides={"testing": 4})
    )
    _brief_review(ledger, ctx, file_id)
    agent_id = _start_reviewer(ledger, ctx)

    assert ledger.issue_list(REVIEWER, agent_id, file_id) == []


def test_a_review_handoff_needs_the_review_argument(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    with pytest.raises(LedgerError, match="review="):
        ledger.handoff_submit(REVIEWER, agent_id, file_id, [], [])


def test_an_author_cannot_pass_review_marks(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    coder = spawn_coder(ledger, ctx, AUTHOR, SOURCE, TESTS)
    file_id = file_id_for(ledger, SOURCE)
    with pytest.raises(LedgerError, match="review brief"):
        ledger.handoff_submit(
            AUTHOR, coder["agent_id"], file_id, [], [], review={"result": "no change"}
        )


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda m: [], "has no mark"),
        (lambda m: m + [m[0]], "marked twice"),
        (lambda m: m + [{"id": 99, "met": True}], "no requirement 99"),
        (lambda m: [{"id": m[0]["id"], "met": False}], "file and line"),
    ],
)
def test_marks_must_cover_every_requirement(ledger: Ledger, change, message: str) -> None:
    _, _, file_id, agent_id = _review(ledger)
    review = _no_change(ledger)
    review["marks"] = change(review["marks"])
    with pytest.raises(LedgerError, match=message):
        _submit(ledger, agent_id, file_id, review)


def test_no_change_refuses_an_unmet_requirement(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    with pytest.raises(LedgerError, match="not met"):
        _submit(ledger, agent_id, file_id, _no_change(ledger, marks=_marks(ledger, unmet=(1,))))


def test_no_change_refuses_a_changed_file(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    _add_test(ledger)
    with pytest.raises(LedgerError, match="changed"):
        _submit(ledger, agent_id, file_id, _no_change(ledger))


def test_fixed_refuses_an_unchanged_file(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    with pytest.raises(LedgerError, match="nothing changed"):
        _submit(ledger, agent_id, file_id, {"result": "fixed", "marks": _marks(ledger)})


def test_no_change_needs_scores_that_pass(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    with pytest.raises(LedgerError, match="ratings"):
        _submit(ledger, agent_id, file_id, {"result": "no change", "marks": _marks(ledger)})
    with pytest.raises(LedgerError, match="do not pass"):
        _submit(ledger, agent_id, file_id, _no_change(ledger, ratings=all_ratings(7)))


def test_a_fixed_review_needs_a_fresh_self_review(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    _add_test(ledger)
    ledger.graph_upsert(
        REVIEWER, agent_id, [{"id": "swarmtest_good", "anchors": [f"{SOURCE}#add"]}]
    )
    with pytest.raises(LedgerError, match="self review"):
        _submit(ledger, agent_id, file_id, {"result": "fixed", "marks": _marks(ledger)})


def test_a_changed_file_needs_a_passing_run_after_the_change(ledger: Ledger) -> None:
    _, _, file_id, agent_id = _review(ledger)
    _edit(ledger, SOURCE, "a + b", "a + b + 1")
    with pytest.raises(LedgerError, match="tests are not passing"):
        _submit(ledger, agent_id, file_id, {"result": "fixed", "marks": _marks(ledger)})


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("    assert add(1, 2) == 3\n", "    assert True\n"),
        ("    assert add(1, 2) == 3\n", "    return\n    assert add(1, 2) == 3\n"),
        ("def test_add():\n    assert add(1, 2) == 3\n", ""),
    ],
)
def test_a_removed_or_weakened_test_is_refused(ledger: Ledger, old: str, new: str) -> None:
    _, _, file_id, agent_id = _review(ledger)
    _edit(ledger, TESTS, old, new)
    with pytest.raises(LedgerError, match="removes or weakens a test"):
        _submit(ledger, agent_id, file_id, {"result": "fixed", "marks": _marks(ledger)})


@pytest.mark.parametrize(
    ("added", "weakens"),
    [
        ("\n\ndef test_more():\n    assert True\n", False),
        ("\n\nimport os\n", False),
        ("\n\npytestmark = pytest.mark.xfail\n", True),
        ("\n\ndef test_add():\n    pass\n", True),
        ("\n\ndef add(a, b):\n    return 3\n", True),
        ("\n\ndef setup_function():\n    pass\n", True),
        ("\n\n@pytest.fixture(autouse=True)\ndef stub():\n    pass\n", True),
    ],
)
def test_python_additions_that_change_old_tests_are_refused(added: str, weakens: bool) -> None:
    old = "from pkg.good import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    assert (weakened_test("test_good.py", old, old + added) is not None) is weakens


def test_other_languages_only_protect_existing_lines() -> None:
    old = "test('a', () => {\n  expect(a()).toBe(1);\n});\n"
    assert weakened_test("a.test.js", old, old + "test('b', () => {});\n") is None
    assert weakened_test("a.test.js", old, old.replace("toBe(1)", "toBeDefined()")) is not None
    assert weakened_test("a.test.js", old, old.replace("{\n", "{\n  return;\n")) is None


def test_no_change_is_approved_without_a_lead_score(ledger: Ledger) -> None:
    ctx, target, file_id, agent_id = _review(ledger)

    handoff = _submit(ledger, agent_id, file_id, _no_change(ledger))

    assert handoff["review_result"] == "no change"
    assert handoff["superseded_handoff_ids"] == [target["handoff_id"]]
    assert handoff["compared_at"] is not None
    pointer = ledger.conn.execute("SELECT pointer FROM wakeups ORDER BY wakeup_id DESC").fetchone()[
        0
    ]
    assert "no change" in pointer
    assert f"handoff {handoff['handoff_id']}" in pointer
    assert f"review {handoff['review_id']}" in pointer
    approved = ledger.approve(LEAD, ctx["lead"]["agent_id"], handoff["handoff_id"])
    assert approved["state"] == "approved"


def test_no_change_still_blocks_approval_on_an_open_issue(ledger: Ledger) -> None:
    ctx, _, file_id, agent_id = _review(ledger)
    handoff = _submit(ledger, agent_id, file_id, _no_change(ledger))
    ledger.issue_open(LEAD, ctx["lead"]["agent_id"], file_id, "Stray", "Found later.")
    with pytest.raises(LedgerError, match="open issue"):
        ledger.approve(LEAD, ctx["lead"]["agent_id"], handoff["handoff_id"])


def test_a_fixed_file_keeps_the_leads_blind_score(ledger: Ledger) -> None:
    ctx, _, file_id, agent_id = _review(ledger)
    _fix(ledger, agent_id, file_id)
    handoff = _submit(
        ledger, agent_id, file_id, {"result": "fixed", "marks": _marks(ledger, unmet=(1,))}
    )
    lead_id = ctx["lead"]["agent_id"]

    with pytest.raises(LedgerError, match="review_compare has not run"):
        ledger.approve(LEAD, lead_id, handoff["handoff_id"])
    diff = ledger.handoff_diff(LEAD, lead_id, handoff["handoff_id"])
    assert "test_add_zero" in diff["diff"]
    assert diff["review"]["result"] == "fixed"
    ledger.score_record(LEAD, lead_id, file_id, all_ratings(10), all_applicable(), "lead")
    ledger.review_compare(LEAD, lead_id, handoff["handoff_id"])
    assert ledger.approve(LEAD, lead_id, handoff["handoff_id"])["state"] == "approved"


def test_cannot_fix_needs_a_reason_and_is_never_approved(ledger: Ledger) -> None:
    ctx, _, file_id, agent_id = _review(ledger)
    review = {"result": "cannot fix", "marks": _marks(ledger, unmet=(1,))}
    with pytest.raises(LedgerError, match="reason"):
        _submit(ledger, agent_id, file_id, review)
    handoff = _submit(ledger, agent_id, file_id, review | {"reason": "needs another file"})
    lead_id = ctx["lead"]["agent_id"]
    ledger.score_record(LEAD, lead_id, file_id, all_ratings(10), all_applicable(), "lead")
    ledger.review_compare(LEAD, lead_id, handoff["handoff_id"])

    with pytest.raises(LedgerError, match="cannot fix"):
        ledger.approve(LEAD, lead_id, handoff["handoff_id"])
    deferral = ledger.accept_incomplete(LEAD, lead_id, handoff["handoff_id"], "agreed")
    assert "needs another file" in deferral["open_issues_json"]


def test_a_second_review_needs_a_reason(ledger: Ledger) -> None:
    ctx, _, file_id, agent_id = _review(ledger)
    _submit(ledger, agent_id, file_id, _no_change(ledger))
    second = "coder-p1-module-1-good-again"

    with pytest.raises(LedgerError, match="reason"):
        _brief_review(ledger, ctx, file_id, name=second)
    _brief_review(ledger, ctx, file_id, name=second, reason="the first marks look shallow")

    assert ledger.who_owns(SOURCE)["owner"] == second


def test_the_first_reviewer_cannot_review_again(ledger: Ledger) -> None:
    ctx, _, file_id, agent_id = _review(ledger)
    _submit(ledger, agent_id, file_id, _no_change(ledger))
    ledger.agent_release(LEAD, ctx["lead"]["agent_id"], agent_id)
    with pytest.raises(LedgerError, match="wrote"):
        _brief_review(ledger, ctx, file_id, reason="again")


def test_a_voided_review_brief_returns_the_claim(ledger: Ledger) -> None:
    ctx, _, file_id = _author_handoff(ledger)
    _brief_review(ledger, ctx, file_id)

    ledger.agent_release(LEAD, ctx["lead"]["agent_id"], REVIEWER)

    assert ledger.who_owns(SOURCE)["owner"] == AUTHOR
    _brief_review(ledger, ctx, file_id, name="coder-p1-module-1-good-again")


@pytest.mark.parametrize("reviews", [1, 2])
def test_a_regression_after_a_no_change_review_restores_past_the_reviewed_copy(
    ledger: Ledger, reviews: int
) -> None:
    ctx, first, file_id = _author_handoff(ledger)
    lead_id = ctx["lead"]["agent_id"]
    author_id = ctx["author"]["agent_id"]
    original = (ledger.repo_root / SOURCE).read_bytes()
    ledger.score_record(LEAD, lead_id, file_id, all_ratings(10), all_applicable(), "lead")
    ledger.return_work(LEAD, lead_id, first["handoff_id"], ["tidy"], [])

    _edit(ledger, SOURCE, "a + b", "b + a")
    ledger.brief_read(author_id, AUTHOR)
    ledger.graph_upsert(AUTHOR, author_id, [{"id": "swarmtest_good"}])
    ledger.score_record(AUTHOR, author_id, file_id, all_ratings(10), all_applicable(), "self")
    ledger.handoff_submit(AUTHOR, author_id, file_id, [], [])
    _brief_review(ledger, ctx, file_id)
    agent_id = _start_reviewer(ledger, ctx)
    ratings = all_ratings(10, overrides={"testing": 7})
    ledger.settings.rubric.target = 60
    _submit(ledger, agent_id, file_id, _no_change(ledger, ratings=ratings))
    if reviews == 2:
        again = "coder-p1-module-1-good-again"
        _brief_review(ledger, ctx, file_id, name=again, reason="check the first marks")
        again_id = _start_reviewer(ledger, ctx, again)
        marks = [
            {"id": r["id"], "met": True} for r in ledger.brief_get(again, again)["requirements"]
        ]
        review = _no_change(ledger, marks=marks, ratings=ratings)
        _submit(ledger, again_id, file_id, review, name=again)

    assert ledger.attempt_record(LEAD, lead_id, file_id)["outcome"] == "regression"
    assert (ledger.repo_root / SOURCE).read_bytes() == original


def test_an_existing_ledger_gains_the_review_columns(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    connect(path).close()
    old = sqlite3.connect(path)
    for table, column in (
        ("briefs", "review_of_handoff_id"),
        ("briefs", "review_reason"),
        ("handoffs", "review_result"),
        ("handoffs", "review_marks_json"),
    ):
        old.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    old.execute("PRAGMA user_version = 0")
    old.commit()
    old.close()

    conn = connect(path)

    columns = {row[1] for row in conn.execute("PRAGMA table_info(handoffs)")}
    assert {"review_result", "review_marks_json"} <= columns
    conn.close()
