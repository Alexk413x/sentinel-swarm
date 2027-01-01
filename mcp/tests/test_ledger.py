from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import bootstrap_module, insert_passing_test_run, register_agent, review_scores

from swarm_ledger import sessions
from swarm_ledger.db import write_tx
from swarm_ledger.hooks import events
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.settings import load_settings

pytestmark = pytest.mark.usefixtures("claude_sessions")


def _second_module(ledger: Ledger, ctx: dict) -> int:
    manager = ctx["manager"]
    module = ledger.module_add("mgr-p1-phase-1", manager["agent_id"], ctx["phase_id"], "module-2")
    return module["module_id"]


def _accept_module(ledger: Ledger, ctx: dict) -> dict:
    insert_passing_test_run(ledger, ctx["run_id"], ctx["manager"]["agent_id"], "phase")
    return ledger.module_review(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        ctx["module_id"],
        "accepted",
        "looks good",
        scores=review_scores(),
    )


def _hand_up_and_accept_phase(ledger: Ledger, ctx: dict) -> dict:
    ledger.phase_update("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["phase_id"], "handed_up")
    insert_passing_test_run(ledger, ctx["run_id"], ctx["oracle_id"], "full")
    return ledger.phase_review(
        "oracle", ctx["oracle_id"], ctx["phase_id"], "accepted", "ship it", scores=review_scores()
    )


# -- settings -----------------------------------------------------------------


def test_settings_defaults(tmp_path: Path) -> None:
    settings = load_settings(tmp_path)
    assert settings.runtime["oracle"] == "session"
    assert settings.runtime["coder"] == "session"
    assert settings.models["oracle"] == ["opus"]
    assert settings.models["coder"] == ["haiku"]
    assert settings.rubric.target == 90
    assert settings.rubric.floor == 70
    assert settings.escalation.rounds == 3
    assert settings.escalation.attempts_per_round == 3
    assert settings.test_command is None
    assert settings.parallelism_cap == 16


def test_settings_missing_file_falls_back_to_defaults(tmp_path: Path) -> None:
    settings = load_settings(tmp_path / "does-not-exist")
    assert settings.models["lead"] == ["sonnet"]


def test_settings_overrides_from_frontmatter_fall_back_key_by_key(tmp_path: Path) -> None:
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / "sentinel-swarm.local.md").write_text(
        "---\n"
        "rubric:\n"
        "  target: 95\n"
        "escalation:\n"
        "  rounds: 5\n"
        "test_command: pytest -q {target}\n"
        "parallelism_cap: 4\n"
        "---\n"
        "\n"
        "# local settings\n",
        encoding="utf-8",
    )
    settings = load_settings(tmp_path)
    assert settings.rubric.target == 95
    assert settings.rubric.floor == 70
    assert settings.escalation.rounds == 5
    assert settings.escalation.attempts_per_round == 3
    assert settings.test_command == "pytest -q {target}"
    assert settings.parallelism_cap == 4
    assert settings.models["oracle"] == ["opus"]


@pytest.mark.parametrize(
    "line,expected",
    [
        ("", None),
        ("time_budget_minutes:\n", None),
        ("time_budget_minutes: 45\n", 45),
        ("time_budget_minutes: '30'\n", 30),
        ("time_budget_minutes: 0\n", None),
        ("time_budget_minutes: -5\n", None),
        ("time_budget_minutes: soon\n", None),
        ("time_budget_minutes: true\n", None),
    ],
)
def test_time_budget_minutes_reads_a_positive_whole_number_or_nothing(
    tmp_path: Path, line: str, expected: int | None
) -> None:
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    (claude_dir / "sentinel-swarm.local.md").write_text(f"---\n{line}---\n", encoding="utf-8")
    settings = load_settings(tmp_path)
    assert settings.time_budget_minutes == expected
    assert json.loads(settings.snapshot())["time_budget_minutes"] == expected


def test_the_settings_example_leaves_the_time_budget_empty(repo_root: Path) -> None:
    text = (repo_root / "templates" / "sentinel-swarm.local.md.example").read_text(encoding="utf-8")
    assert "\ntime_budget_minutes:\n" in text


def test_settings_snapshot_is_json(tmp_path: Path) -> None:
    settings = load_settings(tmp_path)
    data = json.loads(settings.snapshot())
    assert data["rubric"]["target"] == 90
    assert data["escalation"]["rounds"] == 3


def test_fake_repo_settings_have_the_overridden_test_command(ledger: Ledger) -> None:
    assert ledger.settings.test_command == "pytest -q {target}"


# -- run lifecycle --------------------------------------------------------------


def test_run_start_binds_the_oracle(ledger: Ledger) -> None:
    started = ledger.run_start(prd="Build X", session_id="sess-1")
    oracle = started["oracle"]
    assert started["run"]["state"] == "active"
    assert oracle["agent_id"] == "sess-1"
    assert oracle["name"] == "oracle"
    assert oracle["role"] == "oracle"
    assert oracle["state"] == "working"
    assert oracle["model"] == "opus"
    assert oracle["runtime"] == "session"


def _write_oracle_file(repo: Path, model_line: str) -> None:
    path = repo / ".claude" / "agents" / "swarm-oracle.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: swarm-oracle\n{model_line}---\n\nBody.\n", encoding="utf-8")


def test_run_start_records_the_oracle_files_model(ledger: Ledger, host: Path) -> None:
    _write_oracle_file(host, "model: fable\n")
    assert ledger.run_start(prd="Build X", session_id="sess-1")["oracle"]["model"] == "fable"

    ledger.agent_stop("sess-1", end_reason="exit")
    _write_oracle_file(host, "model: sonnet\n")
    resumed = ledger.run_start(prd="ignored", session_id="sess-2")
    assert resumed["oracle"]["model"] == "sonnet"


def test_run_start_falls_back_to_the_approved_list_without_a_file_model(
    ledger: Ledger, host: Path
) -> None:
    _write_oracle_file(host, "")
    started = ledger.run_start(prd="Build X", session_id="sess-1")
    assert started["oracle"]["model"] == ledger.settings.models["oracle"][0]


def test_run_start_twice_keeps_one_active_run(ledger: Ledger) -> None:
    first = ledger.run_start(prd="Build X", session_id="sess-1")
    second = ledger.run_start(prd="Build Y", session_id="sess-2")
    assert second["resumed"] is True
    assert second["run"]["run_id"] == first["run"]["run_id"]
    assert second["run"]["prd"] == "Build X"
    active = ledger.conn.execute("SELECT COUNT(*) AS n FROM runs WHERE state = 'active'")
    assert active.fetchone()["n"] == 1
    live_oracles = ledger.conn.execute(
        "SELECT agent_id FROM agents WHERE role = 'oracle' AND ended_at IS NULL"
    ).fetchall()
    assert [r["agent_id"] for r in live_oracles] == ["sess-2"]


def test_run_status_reports_phases_agents_and_open_items(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    status = ledger.run_status("oracle", ctx["oracle_id"])
    assert status["run"]["state"] == "active"
    assert len(status["phases"]) == 1
    assert len(status["agents"]) == 3
    assert status["issues"] == []
    assert status["directives"] == []


def test_run_status_and_status_tree_leave_out_the_prd_and_session_ids(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    for read in (ledger.run_status, ledger.status_tree):
        result = read("oracle", ctx["oracle_id"])
        assert "prd" not in result["run"]
        assert "settings_json" not in result["run"]
        assert all("agent_id" not in agent for agent in result["agents"])
        assert {agent["name"] for agent in result["agents"]} >= {"oracle"}
        assert read("oracle", ctx["oracle_id"], include_prd=True)["run"]["prd"]


def test_run_finish_refuses_when_a_phase_is_not_approved(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.run_finish("oracle", ctx["oracle_id"], "success")


def test_run_finish_refuses_when_a_file_claim_is_live(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "src/a.py",
        "tests/test_a.py",
        "coder-p1-module-1-c1",
    )
    # Bypasses phase_update's own review gates: this test isolates run_finish's live-claim
    # check, which a live claim's owning module would otherwise never let reach "approved".
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET state = 'approved' WHERE phase_id = ?", (ctx["phase_id"],))
    with pytest.raises(LedgerError):
        ledger.run_finish("oracle", ctx["oracle_id"], "success")


def test_run_finish_refuses_when_a_directive_is_open(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    # Bypasses phase_update's own review gates: this test isolates run_finish's open-directive
    # check.
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET state = 'approved' WHERE phase_id = ?", (ctx["phase_id"],))
    ledger.directive_submit("watchdog", "watchdog", "Agent X looks stuck.")
    with pytest.raises(LedgerError):
        ledger.run_finish("oracle", ctx["oracle_id"], "success")


def test_handed_up_refuses_while_a_lead_of_the_phase_is_live(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="lead-p1-module-1"):
        ledger.phase_update("mgr-p1-phase-1", "mgr-agent", ctx["phase_id"], "handed_up")

    ledger.agent_release("mgr-p1-phase-1", "mgr-agent", ctx["lead"]["agent_id"])
    _accept_module(ledger, ctx)
    phase = ledger.phase_update("mgr-p1-phase-1", "mgr-agent", ctx["phase_id"], "handed_up")
    assert phase["state"] == "handed_up"


def test_phase_approval_releases_the_manager_and_everything_under_it(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module(ledger, ctx)
    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])
    _hand_up_and_accept_phase(ledger, ctx)
    ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")

    rows = ledger.conn.execute(
        "SELECT name, state, ended_at FROM agents WHERE role IN ('manager', 'lead')"
    ).fetchall()
    assert {(r["name"], r["state"]) for r in rows} == {
        ("mgr-p1-phase-1", "released"),
        ("lead-p1-module-1", "released"),
    }
    assert all(r["ended_at"] is not None for r in rows)


def test_run_finish_releases_every_agent_left_live(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET state = 'approved' WHERE phase_id = ?", (ctx["phase_id"],))
    ledger.run_finish("oracle", ctx["oracle_id"], "success")

    live = ledger.conn.execute("SELECT name FROM agents WHERE ended_at IS NULL").fetchall()
    assert live == []


def test_run_finish_succeeds_once_the_run_is_clear(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    _accept_module(ledger, ctx)
    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])
    _hand_up_and_accept_phase(ledger, ctx)
    ledger.phase_update("oracle", ctx["oracle_id"], ctx["phase_id"], "approved")
    result = ledger.run_finish("oracle", ctx["oracle_id"], "success")
    assert result["state"] == "finished"
    assert result["outcome"] == "success"
    assert result["ended_at"] is not None


def test_profile_set_is_oracle_only_and_updates_settings(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.profile_set("mgr-p1-phase-1", ctx["manager"]["agent_id"], test_command="pytest")

    result = ledger.profile_set("oracle", ctx["oracle_id"], build_command="npm run build")
    assert result["build_command"] == "npm run build"
    assert result["test_command"] == "pytest -q {target}"
    assert ledger.settings.build_command == "npm run build"


def test_guidelines_set_is_oracle_only_and_get_returns_the_latest(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.guidelines_set("mgr-p1-phase-1", ctx["manager"]["agent_id"], "nope")

    ledger.guidelines_set("oracle", ctx["oracle_id"], "Keep functions under 40 lines.")
    ledger.guidelines_set("oracle", ctx["oracle_id"], "Keep functions under 30 lines.")
    latest = ledger.guidelines_get("mgr-p1-phase-1", ctx["manager"]["agent_id"])
    assert latest["body"] == "Keep functions under 30 lines."


# -- phases and dependencies ----------------------------------------------------


def test_phase_deps_and_plan_unlocked(ledger: Ledger) -> None:
    started = ledger.run_start(prd="Build X", session_id="sess-1")
    oracle_id = started["oracle"]["agent_id"]
    run_id = started["run"]["run_id"]

    phase_1 = ledger.phase_add("oracle", oracle_id, "phase-1")
    phase_2 = ledger.phase_add("oracle", oracle_id, "phase-2", depends_on=[phase_1["phase_id"]])

    unlocked = {p["phase_id"] for p in ledger.plan_unlocked("oracle", oracle_id)}
    assert unlocked == {phase_1["phase_id"]}

    # phase-1 has no modules, so its own module-review gate is vacuous; it still needs to go
    # through handed_up and an accepted phase_review before it can be approved.
    ledger.phase_update("oracle", oracle_id, phase_1["phase_id"], "unlocked")
    ledger.phase_update("oracle", oracle_id, phase_1["phase_id"], "working")
    ledger.phase_update("oracle", oracle_id, phase_1["phase_id"], "handed_up")
    insert_passing_test_run(ledger, run_id, oracle_id, "full")
    ledger.phase_review(
        "oracle",
        oracle_id,
        phase_1["phase_id"],
        "accepted",
        "nothing to build",
        scores=review_scores(),
    )
    ledger.phase_update("oracle", oracle_id, phase_1["phase_id"], "approved")

    unlocked_after = {p["phase_id"] for p in ledger.plan_unlocked("oracle", oracle_id)}
    assert unlocked_after == {phase_2["phase_id"]}


def test_module_add_refuses_a_phase_that_is_not_the_managers_own(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    other_phase = ledger.phase_add("oracle", ctx["oracle_id"], "phase-2")
    with pytest.raises(LedgerError):
        ledger.module_add(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], other_phase["phase_id"], "module-x"
        )


# -- briefs -----------------------------------------------------------------------


def test_brief_create_refuses_wrong_child_role(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.brief_create(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "coder-p1-module-1-x",
            "coder",
            "sonnet",
            "body",
        )


def test_brief_create_refuses_unapproved_model(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.brief_create(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "lead-p1-module-2",
            "lead",
            "haiku",
            "body",
            module_id=_second_module(ledger, ctx),
        )


def test_brief_create_refuses_a_name_a_live_agent_holds(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.brief_create(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "lead-p1-module-1",
            "lead",
            "sonnet",
            "body",
            module_id=ctx["module_id"],
        )


def test_brief_create_refuses_a_duplicate_unacked_brief(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    module_id = _second_module(ledger, ctx)
    ledger.brief_create(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-2",
        "lead",
        "sonnet",
        "first",
        module_id=module_id,
    )
    with pytest.raises(LedgerError):
        ledger.brief_create(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "lead-p1-module-2",
            "lead",
            "sonnet",
            "second",
            module_id=module_id,
        )


def test_brief_get_returns_the_latest_and_raises_when_missing(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    brief = ledger.brief_get("lead-p1-module-1", "lead-p1-module-1")
    assert brief["child_name"] == "lead-p1-module-1"
    with pytest.raises(LedgerError):
        ledger.brief_get("nobody", "does-not-exist")


def test_brief_ack_binds_the_placeholder_row_from_a_registered_agent(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    module_id = _second_module(ledger, ctx)
    ledger.brief_create(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-2",
        "lead",
        "sonnet",
        "body",
        module_id=module_id,
    )
    placeholder = register_agent(
        ledger, "lead-2-agent", "lead", parent_agent_id=ctx["manager"]["agent_id"]
    )
    assert placeholder["state"] == "registered"
    assert placeholder["name"] == "lead-2-agent"

    bound = ledger.brief_ack("lead-p1-module-2", "lead-2-agent")
    assert bound["agent_id"] == "lead-2-agent"
    assert bound["name"] == "lead-p1-module-2"
    assert bound["role"] == "lead"
    assert bound["state"] == "working"
    assert bound["module_id"] == module_id


def test_brief_ack_refuses_when_no_unacked_brief_exists(ledger: Ledger) -> None:
    with pytest.raises(LedgerError):
        ledger.brief_ack("nobody", "agent-x")


def test_brief_ack_refuses_when_the_agent_id_is_already_bound(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.brief_create(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-2",
        "lead",
        "sonnet",
        "body",
        module_id=_second_module(ledger, ctx),
    )
    with pytest.raises(LedgerError):
        ledger.brief_ack("lead-p1-module-2", ctx["lead"]["agent_id"])


def test_brief_ack_refuses_when_a_live_agent_already_holds_the_name(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.brief_create(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-2",
        "lead",
        "sonnet",
        "body",
        module_id=_second_module(ledger, ctx),
    )
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO agents (agent_id, name, role, state, started_at) "
            "VALUES ('ghost', 'lead-p1-module-2', 'lead', 'working', "
            "strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        )
    register_agent(ledger, "lead-2-agent", "lead", parent_agent_id=ctx["manager"]["agent_id"])
    with pytest.raises(LedgerError):
        ledger.brief_ack("lead-p1-module-2", "lead-2-agent")


# -- identity -----------------------------------------------------------------


def test_resolve_refuses_a_caller_name_that_does_not_match_the_agent_id(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.run_status("someone-else", ctx["oracle_id"])


# -- agent lifecycle ------------------------------------------------------------


def test_agent_heartbeat_ignores_an_unknown_agent(ledger: Ledger) -> None:
    assert ledger.agent_heartbeat("nope") == {"known": False}


def test_agent_heartbeat_does_not_write_an_agent_event(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    before = len(ledger.events(agent_id=ctx["lead"]["agent_id"]))
    ledger.agent_heartbeat(ctx["lead"]["agent_id"], activity="writing code")
    after = len(ledger.events(agent_id=ctx["lead"]["agent_id"]))
    assert after == before


def test_agent_stop_does_not_end_a_working_agent(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    result = ledger.agent_stop(ctx["lead"]["agent_id"])
    assert result == {"ended": False, "state": "working"}
    row = ledger.conn.execute(
        "SELECT ended_at FROM agents WHERE agent_id = ?", (ctx["lead"]["agent_id"],)
    ).fetchone()
    assert row["ended_at"] is None


def test_agent_stop_ignores_an_unknown_agent(ledger: Ledger) -> None:
    assert ledger.agent_stop("nope") == {"ended": False, "state": "unknown"}


def test_agent_stop_ends_a_released_agent_and_records_tokens(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])
    result = ledger.agent_stop(
        ctx["lead"]["agent_id"],
        transcript_path="/tmp/t.jsonl",
        tokens={"input_tokens": 10, "output_tokens": 5},
        end_reason="handoff",
    )
    assert result["ended"] is True
    assert result["ended_at"] is not None
    assert result["transcript_path"] == "/tmp/t.jsonl"
    assert result["input_tokens"] == 10
    assert result["output_tokens"] == 5
    assert result["end_reason"] == "handoff"


def test_agent_release_requires_the_actual_parent(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.agent_release("oracle", ctx["oracle_id"], ctx["lead"]["agent_id"])


# -- file ownership -------------------------------------------------------------


def test_claim_file_requires_lead_role(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.claim_file(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "src/a.py",
            "tests/test_a.py",
            "coder-p1-module-1-c1",
        )


def test_claim_file_refuses_a_duplicate_live_claim(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_name, lead_id = "lead-p1-module-1", ctx["lead"]["agent_id"]
    ledger.claim_file(lead_name, lead_id, "src/a.py", "tests/test_a.py", "coder-p1-module-1-c1")
    with pytest.raises(LedgerError):
        ledger.claim_file(lead_name, lead_id, "src/a.py", "tests/test_a.py", "coder-p1-module-1-c2")


def test_claim_file_refuses_a_second_live_claim_for_one_coder(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_name, lead_id = "lead-p1-module-1", ctx["lead"]["agent_id"]
    ledger.claim_file(lead_name, lead_id, "src/a.py", "tests/test_a.py", "coder-p1-module-1-c1")
    with pytest.raises(LedgerError, match="one Coder owns one file"):
        ledger.claim_file(lead_name, lead_id, ".gitignore", None, "coder-p1-module-1-c1")
    ledger.release_file(lead_name, lead_id, "src/a.py")
    assert ledger.claim_file(lead_name, lead_id, ".gitignore", None, "coder-p1-module-1-c1")[
        "path"
    ] == (".gitignore")


def test_who_owns_and_release_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "src/a.py",
        "tests/test_a.py",
        "coder-p1-module-1-c1",
    )
    owned = ledger.who_owns("src/a.py")
    assert owned["owner"] == "coder-p1-module-1-c1"

    ledger.release_file("lead-p1-module-1", ctx["lead"]["agent_id"], "src/a.py")
    released = ledger.who_owns("src/a.py")
    assert released["owner"] is None


def test_run_status_and_status_tree_name_a_files_owner(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "src/a.py",
        "tests/test_a.py",
        "coder-p1-module-1-c1",
    )

    status = ledger.run_status("oracle", ctx["oracle_id"])
    tree = ledger.status_tree("oracle", ctx["oracle_id"])

    assert [f["owner"] for f in status["files"]] == ["coder-p1-module-1-c1"]
    assert "owner_agent_id" not in status["files"][0]
    tree_files = tree["phases"][0]["modules"][0]["files"]
    assert [f["owner"] for f in tree_files] == ["coder-p1-module-1-c1"]


# -- messages -----------------------------------------------------------------


def test_message_post_and_inbox_marks_messages_read(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.message_post(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-1",
        "Start on module-1.",
        type="change",
    )
    inbox = ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert [m["body"] for m in inbox["messages"]] == ["Start on module-1."]
    assert inbox["remaining"] == 0
    assert ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"]) == {
        "messages": [],
        "remaining": 0,
    }


def test_message_post_refuses_a_name_not_registered_in_the_run(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="registered names"):
        ledger.message_post(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], "lead-l", "Typo.", type="change"
        )
    assert ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])["messages"] == []


def test_message_inbox_skips_a_same_named_agent_s_mail_from_an_earlier_run(
    ledger: Ledger,
) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute("INSERT INTO runs (run_id, prd, state) VALUES (1, 'old', 'finished')")
        conn.execute(
            "INSERT INTO messages (run_id, from_name, to_name, body) "
            "VALUES (1, 'mgr-p1-phase-1', 'lead-p1-module-1', 'Run 1 mail.')"
        )
    ctx = bootstrap_module(ledger)
    assert ctx["run_id"] == 2
    ledger.message_post(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-1",
        "Run 2 mail.",
        type="change",
    )

    inbox = ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert [m["body"] for m in inbox["messages"]] == ["Run 2 mail."]
    assert inbox["remaining"] == 0
    old = ledger.conn.execute("SELECT read_at FROM messages WHERE run_id = 1").fetchone()
    assert old["read_at"] is None


def test_message_post_refuses_a_body_over_2000_characters(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="at most 2000"):
        ledger.message_post(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "lead-p1-module-1",
            "x" * 2_001,
            type="change",
        )
    ledger.message_post(
        "mgr-p1-phase-1", ctx["manager"]["agent_id"], "lead-p1-module-1", "x" * 2_000, type="change"
    )


def test_message_inbox_stops_at_40000_characters_and_leaves_the_rest_unread(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        for letter in "abc":
            conn.execute(
                "INSERT INTO messages (run_id, from_name, to_name, body) VALUES (?, 'ledger', "
                "'lead-p1-module-1', ?)",
                (ctx["run_id"], letter * 15_000),
            )

    first = ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert [m["body"][0] for m in first["messages"]] == ["a", "b"]
    assert first["remaining"] == 1
    third = ledger.conn.execute("SELECT read_at FROM messages WHERE body LIKE 'c%'").fetchone()
    assert third["read_at"] is None

    second = ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert [m["body"][0] for m in second["messages"]] == ["c"]
    assert second["remaining"] == 0


def test_message_inbox_returns_one_ledger_written_message_over_the_budget(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO messages (run_id, from_name, to_name, body) VALUES (?, 'ledger', "
            "'lead-p1-module-1', ?)",
            (ctx["run_id"], "x" * 45_000),
        )
    inbox = ledger.message_inbox("lead-p1-module-1", ctx["lead"]["agent_id"])
    assert len(inbox["messages"]) == 1
    assert inbox["remaining"] == 0


# -- directives -----------------------------------------------------------------


def test_directive_round_trip(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    directive = ledger.directive_submit("user_chat", "alex", "Change the plan.")
    inbox = ledger.directive_inbox("oracle", ctx["oracle_id"])
    assert directive["directive_id"] in {d["directive_id"] for d in inbox}

    resolved = ledger.directive_resolve(
        "oracle", ctx["oracle_id"], directive["directive_id"], "applied", "Updated phase 1."
    )
    assert resolved["state"] == "resolved"
    assert resolved["outcome"] == "applied"

    inbox_after = ledger.directive_inbox("oracle", ctx["oracle_id"])
    assert directive["directive_id"] not in {d["directive_id"] for d in inbox_after}


def _owed_to_oracle(ledger: Ledger, ctx: dict) -> list[dict]:
    return [
        dict(row)
        for row in ledger.conn.execute(
            "SELECT * FROM wakeups WHERE to_agent_id = ? AND from_agent_id = to_agent_id "
            "AND reason = 'user_directive' AND sent_at IS NULL",
            (ctx["oracle_id"],),
        )
    ]


def test_a_user_directive_owes_the_oracle_a_wake_up_from_itself(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.directive_submit("user_chat", "run panel", "SQLite.")
    ledger.directive_submit("outside_session", "alex", "Also add a CLI.")

    owed = _owed_to_oracle(ledger, ctx)
    assert len(owed) == 1
    assert "directive_inbox()" in owed[0]["pointer"]
    taken = ledger.take_self_wakeups(ctx["oracle_id"])
    assert [w["reason"] for w in taken] == ["user_directive"]


def test_reading_the_inbox_settles_the_directive_wake_up(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.directive_submit("user_chat", "run panel", "SQLite.")

    ledger.directive_inbox("oracle", ctx["oracle_id"])

    assert _owed_to_oracle(ledger, ctx) == []


def test_an_unread_directive_keeps_the_wake_up_when_another_is_resolved(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = ledger.directive_submit("user_chat", "alex", "One.")
    ledger.directive_submit("user_chat", "alex", "Two.")

    ledger.directive_resolve("oracle", ctx["oracle_id"], first["directive_id"], "applied", "ok")

    assert len(_owed_to_oracle(ledger, ctx)) == 1


@pytest.mark.parametrize("source", ["watchdog", "driver"])
def test_a_directive_from_the_ledger_itself_owes_no_wake_up(ledger: Ledger, source: str) -> None:
    ctx = bootstrap_module(ledger)
    ledger.directive_submit(source, source, "Stop rule.")

    assert _owed_to_oracle(ledger, ctx) == []


def test_directive_submit_refuses_an_unknown_source(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.directive_submit("carrier-pigeon", "alex", "body")


def test_directive_inbox_and_resolve_are_oracle_only(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    directive = ledger.directive_submit("skill", "setup", "Detected pytest as the runner.")
    with pytest.raises(LedgerError):
        ledger.directive_inbox("mgr-p1-phase-1", ctx["manager"]["agent_id"])
    with pytest.raises(LedgerError):
        ledger.directive_resolve(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], directive["directive_id"], "applied", "ok"
        )


def test_a_needs_user_directive_stays_open_until_the_user_replies(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    asked = ledger.directive_submit("user_chat", "alex", "Use Postgres or SQLite?")

    waiting = ledger.directive_resolve(
        "oracle", ctx["oracle_id"], asked["directive_id"], "needs_user", "Which database?"
    )
    assert (waiting["state"], waiting["outcome"]) == ("open", "needs_user")
    assert waiting["resolved_at"] is None
    inbox = ledger.directive_inbox("oracle", ctx["oracle_id"])
    assert asked["directive_id"] in {d["directive_id"] for d in inbox}

    reply = ledger.directive_submit(
        "outside_session", "alex", "SQLite.", reply_to=asked["directive_id"]
    )
    parent = ledger.conn.execute(
        "SELECT * FROM directives WHERE directive_id = ?", (asked["directive_id"],)
    ).fetchone()
    assert (parent["state"], parent["outcome"]) == ("resolved", "needs_user")
    assert parent["resolved_at"] is not None
    inbox = ledger.directive_inbox("oracle", ctx["oracle_id"])
    assert [d["directive_id"] for d in inbox] == [reply["directive_id"]]
    assert inbox[0]["reply_to"] == asked["directive_id"]


def test_a_needs_user_directive_can_be_resolved_again_by_the_oracle(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    asked = ledger.directive_submit("user_chat", "alex", "Add a CLI?")
    ledger.directive_resolve("oracle", ctx["oracle_id"], asked["directive_id"], "needs_user", "?")

    done = ledger.directive_resolve(
        "oracle", ctx["oracle_id"], asked["directive_id"], "scheduled", "Phase 3."
    )
    assert (done["state"], done["outcome"]) == ("resolved", "scheduled")


def test_directive_resolve_refuses_an_unknown_outcome(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    directive = ledger.directive_submit("user_chat", "alex", "Rename it.")
    with pytest.raises(LedgerError, match="unknown directive outcome 'needs-user'"):
        ledger.directive_resolve(
            "oracle", ctx["oracle_id"], directive["directive_id"], "needs-user", "?"
        )


def test_directive_submit_refuses_a_reply_to_an_unknown_directive(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="reply_to 99"):
        ledger.directive_submit("user_chat", "alex", "Yes.", reply_to=99)


def _directive_row(ledger: Ledger, directive_id: int) -> dict:
    return dict(
        ledger.conn.execute(
            "SELECT * FROM directives WHERE directive_id = ?", (directive_id,)
        ).fetchone()
    )


def test_directive_inbox_records_when_the_oracle_first_read_a_directive(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    directive = ledger.directive_submit("user_chat", "alex", "Scope it to phase 1.")
    assert _directive_row(ledger, directive["directive_id"])["seen_at"] is None

    ledger.directive_inbox("oracle", ctx["oracle_id"])
    first = _directive_row(ledger, directive["directive_id"])["seen_at"]
    assert first is not None

    ledger.directive_inbox("oracle", ctx["oracle_id"])
    assert _directive_row(ledger, directive["directive_id"])["seen_at"] == first


def test_directive_ack_queues_an_open_directive_with_a_note(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    directive = ledger.directive_submit("user_chat", "alex", "Drop the CLI.")

    acked = ledger.directive_ack(
        "oracle", ctx["oracle_id"], directive["directive_id"], "after the phase 1 review"
    )

    assert acked["state"] == "open"
    assert acked["queue_note"] == "after the phase 1 review"
    assert acked["queued_at"] is not None
    assert acked["seen_at"] is not None
    inbox = ledger.directive_inbox("oracle", ctx["oracle_id"])
    assert directive["directive_id"] in {d["directive_id"] for d in inbox}


def test_directive_ack_refuses_a_non_oracle_an_unknown_id_and_a_resolved_directive(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    directive = ledger.directive_submit("user_chat", "alex", "Drop the CLI.")
    with pytest.raises(LedgerError):
        ledger.directive_ack(
            "mgr-p1-phase-1", ctx["manager"]["agent_id"], directive["directive_id"], "later"
        )
    with pytest.raises(LedgerError, match="unknown directive_id 99"):
        ledger.directive_ack("oracle", ctx["oracle_id"], 99, "later")
    with pytest.raises(LedgerError, match="needs a note"):
        ledger.directive_ack("oracle", ctx["oracle_id"], directive["directive_id"], "  ")
    ledger.directive_resolve(
        "oracle", ctx["oracle_id"], directive["directive_id"], "declined", "No."
    )
    with pytest.raises(LedgerError, match="already resolved"):
        ledger.directive_ack("oracle", ctx["oracle_id"], directive["directive_id"], "later")


def test_directive_status_shows_each_user_directive_with_its_state(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    first = ledger.directive_submit("outside_session", "ci", "First one.")
    ledger.directive_inbox("oracle", ctx["oracle_id"])
    seen = ledger.directive_submit("user_chat", "alex", "Seen one.")
    ledger.directive_inbox("oracle", ctx["oracle_id"])
    unseen = ledger.directive_submit("user_chat", "alex", "Unseen one.")
    queued = ledger.directive_submit("skill", "alex", "Queued one.")
    ledger.directive_ack("oracle", ctx["oracle_id"], queued["directive_id"], "after review")
    done = ledger.directive_submit("user_chat", "alex", "Done one.")
    ledger.directive_resolve("oracle", ctx["oracle_id"], done["directive_id"], "applied", "Did it.")
    ledger.directive_submit("watchdog", "watchdog", "Not a user directive.")

    rows = {d["directive_id"]: d for d in ledger.directive_status()}

    assert set(rows) == {d["directive_id"] for d in (first, seen, unseen, queued, done)}
    assert rows[first["directive_id"]]["status"] == "seen"
    assert rows[seen["directive_id"]]["status"] == "seen"
    assert rows[unseen["directive_id"]]["status"] == "unread"
    assert rows[queued["directive_id"]]["status"] == "queued"
    assert rows[queued["directive_id"]]["note"] == "after review"
    assert rows[done["directive_id"]]["status"] == "resolved"
    assert rows[done["directive_id"]]["outcome"] == "applied"
    assert rows[done["directive_id"]]["note"] == "Did it."
    assert all(row["at"] is not None for row in rows.values())


def test_directive_status_keeps_an_old_open_directive_and_caps_the_resolved_ones(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    old = ledger.directive_submit("user_chat", "alex", "Still open.")
    for n in range(7):
        row = ledger.directive_submit("user_chat", "alex", f"Resolved {n}.")
        ledger.directive_resolve("oracle", ctx["oracle_id"], row["directive_id"], "applied", "ok")

    ids = [d["directive_id"] for d in ledger.directive_status(limit=3)]

    assert ids[0] == old["directive_id"]
    assert len(ids) == 4


def test_directive_command_prints_each_directive_with_its_state(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_ledger import directive, env

    ctx = bootstrap_module(ledger)
    monkeypatch.setenv(env.DB_PATH_VAR, str(ledger.repo_root / ".sentinel-swarm" / "ledger.db"))
    sent = ledger.directive_submit("outside_session", "alex", "Scope it to phase 1.")
    ledger.directive_ack("oracle", ctx["oracle_id"], sent["directive_id"], "after the review")

    assert directive.main(["--repo", str(ledger.repo_root), "--status"]) == 0

    [row] = json.loads(capsys.readouterr().out)["directives"]
    assert (row["directive_id"], row["status"], row["note"]) == (
        sent["directive_id"],
        "queued",
        "after the review",
    )


def test_directive_command_needs_a_body_or_status(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_ledger import directive, env

    bootstrap_module(ledger)
    monkeypatch.setenv(env.DB_PATH_VAR, str(ledger.repo_root / ".sentinel-swarm" / "ledger.db"))
    with pytest.raises(SystemExit):
        directive.main(["--repo", str(ledger.repo_root)])
    assert "body" in capsys.readouterr().err


# -- overrides --------------------------------------------------------------------


def test_override_grant_is_oracle_only(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.override_grant(
            "mgr-p1-phase-1",
            ctx["manager"]["agent_id"],
            "hook-4",
            "coder-p1-module-1-c1",
            "src/a.py",
            "urgent fix",
        )


def test_override_consume_marks_the_first_match_used_once(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.override_grant(
        "oracle", ctx["oracle_id"], "hook-4", "coder-p1-module-1-c1", "src/a.py", "urgent fix"
    )
    assert (
        ledger.override_consume(ctx["run_id"], "hook-4", "coder-p1-module-1-c1", "src/a.py") is True
    )
    assert (
        ledger.override_consume(ctx["run_id"], "hook-4", "coder-p1-module-1-c1", "src/a.py")
        is False
    )


# -- issues -----------------------------------------------------------------------


def test_issue_lifecycle_and_escalation_stops_at_the_configured_round_limit(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "src/a.py",
        "tests/test_a.py",
        "coder-p1-module-1-c1",
    )
    file_row = ledger.who_owns("src/a.py")["file"]

    issue = ledger.issue_open(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_row["file_id"],
        "Flaky test",
        "Fails 1 in 10.",
    )
    ledger.idea_record(
        "lead-p1-module-1", ctx["lead"]["agent_id"], issue["issue_id"], "Add a retry.", "tried"
    )

    issues = ledger.issue_list(
        "lead-p1-module-1", ctx["lead"]["agent_id"], file_id=file_row["file_id"]
    )
    assert len(issues) == 1
    assert issues[0]["round"] == 1

    escalated = ledger.issue_escalate(
        "lead-p1-module-1", ctx["lead"]["agent_id"], issue["issue_id"]
    )
    assert escalated["round"] == 2
    assert escalated["escalated_to"] == "mgr-p1-phase-1"
    escalated = ledger.issue_escalate("mgr-p1-phase-1", "mgr-agent", issue["issue_id"])
    assert escalated["round"] == 3
    assert escalated["escalated_to"] == "oracle"
    with pytest.raises(LedgerError):
        ledger.issue_escalate("lead-p1-module-1", ctx["lead"]["agent_id"], issue["issue_id"])

    manager_inbox = ledger.message_inbox("mgr-p1-phase-1", "mgr-agent")["messages"]
    assert [(m["from_name"], m["to_name"]) for m in manager_inbox] == [
        ("lead-p1-module-1", "mgr-p1-phase-1")
    ]
    oracle_inbox = ledger.message_inbox("oracle", ctx["oracle_id"])["messages"]
    assert [(m["from_name"], m["to_name"]) for m in oracle_inbox] == [("mgr-p1-phase-1", "oracle")]


def test_issue_escalate_refuses_an_agent_outside_the_parent_chain(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "src/a.py",
        "tests/test_a.py",
        "coder-p1-module-1-c1",
    )
    file_row = ledger.who_owns("src/a.py")["file"]
    issue = ledger.issue_open(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        file_row["file_id"],
        "Flaky test",
        "Fails 1 in 10.",
    )
    ledger.brief_create(
        "mgr-p1-phase-1",
        "mgr-agent",
        "lead-p1-module-2",
        "lead",
        "sonnet",
        "Own module-2.",
        module_id=_second_module(ledger, ctx),
    )
    register_agent(ledger, "lead-2-agent", "lead", parent_agent_id="mgr-agent")
    ledger.brief_ack("lead-p1-module-2", "lead-2-agent")

    with pytest.raises(LedgerError, match="parent chain"):
        ledger.issue_escalate("lead-p1-module-2", "lead-2-agent", issue["issue_id"])
    assert ledger.issue_list("lead-p1-module-1", ctx["lead"]["agent_id"])[0]["round"] == 1


# -- agent_events audit trail -----------------------------------------------------


def test_every_lifecycle_transition_writes_an_agent_event(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)

    oracle_events = ledger.events(agent_id=ctx["oracle_id"])
    assert any(e["to_state"] == "working" and e["reason"] == "run_start" for e in oracle_events)

    manager_events = ledger.events(agent_id=ctx["manager"]["agent_id"])
    assert any(e["to_state"] == "working" and e["reason"] == "brief_ack" for e in manager_events)

    register_agent(ledger, "coder-agent", "coder", parent_agent_id=ctx["lead"]["agent_id"])
    register_events = ledger.events(agent_id="coder-agent")
    assert any(e["to_state"] == "registered" for e in register_events)

    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])
    lead_events = ledger.events(agent_id=ctx["lead"]["agent_id"])
    assert any(e["to_state"] == "released" for e in lead_events)


# -- resume and phase updates by a Manager ------------------------------------------


def test_run_start_resumes_the_active_run_for_a_new_session(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.agent_stop("sess-1", end_reason="exit")
    resumed = ledger.run_start(prd="ignored", session_id="sess-2")
    assert resumed["resumed"] is True
    assert resumed["oracle"]["agent_id"] == "sess-2"
    assert resumed["oracle"]["state"] == "working"
    status = ledger.run_status("oracle", "sess-2")
    assert status["run"]["run_id"] == resumed["run"]["run_id"]
    manager = ledger.conn.execute(
        "SELECT parent_agent_id FROM agents WHERE agent_id = ?", (ctx["manager"]["agent_id"],)
    ).fetchone()
    assert manager["parent_agent_id"] == "sess-2"
    with pytest.raises(LedgerError):
        ledger.run_status("oracle", "sess-1")


def test_manager_sets_its_own_phase_to_working_and_handed_up_only(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    mgr = ctx["manager"]["agent_id"]
    # bootstrap_module has already set the phase to working, as a Manager's first step does.
    assert (
        ledger.conn.execute(
            "SELECT state FROM phases WHERE phase_id = ?", (ctx["phase_id"],)
        ).fetchone()["state"]
        == "working"
    )
    ledger.agent_release("mgr-p1-phase-1", mgr, ctx["lead"]["agent_id"])
    _accept_module(ledger, ctx)
    assert (
        ledger.phase_update("mgr-p1-phase-1", mgr, ctx["phase_id"], "handed_up")["state"]
        == "handed_up"
    )
    with pytest.raises(LedgerError):
        ledger.phase_update("mgr-p1-phase-1", mgr, ctx["phase_id"], "approved")
    other = ledger.phase_add("oracle", ctx["oracle_id"], "phase-2")
    with pytest.raises(LedgerError):
        ledger.phase_update("mgr-p1-phase-1", mgr, other["phase_id"], "working")


# -- run_pause ----------------------------------------------------------------------


def test_run_pause_is_oracle_only_and_sets_the_run_paused(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError):
        ledger.run_pause("mgr-p1-phase-1", ctx["manager"]["agent_id"], "needs a token")
    with pytest.raises(LedgerError, match="reason"):
        ledger.run_pause("oracle", ctx["oracle_id"], "  ")

    paused = ledger.run_pause("oracle", ctx["oracle_id"], "the API key is missing")
    assert paused["state"] == "paused"
    assert ledger.pause_reason(paused["run_id"]) == "the API key is missing"
    assert ledger.run_status("oracle", ctx["oracle_id"])["run"]["state"] == "paused"
    with pytest.raises(LedgerError, match="already paused"):
        ledger.run_pause("oracle", ctx["oracle_id"], "again")


def test_run_start_resumes_a_paused_run_to_active(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.run_pause("oracle", ctx["oracle_id"], "the API key is missing")
    ledger.agent_stop("sess-1", end_reason="exit")

    resumed = ledger.run_start(prd="ignored", session_id="sess-2")
    assert resumed["resumed"] is True
    assert resumed["run"]["state"] == "active"
    assert resumed["oracle"]["agent_id"] == "sess-2"
    assert any(e["reason"] == "resumed from pause" for e in ledger.events(agent_id="sess-2"))


def test_run_finish_works_while_paused(ledger: Ledger) -> None:
    ledger.run_start(prd="Build X", session_id="sess-1")
    ledger.run_pause("oracle", "sess-1", "waiting on the user")
    finished = ledger.run_finish("oracle", "sess-1", "done")
    assert finished["state"] == "finished"


def test_report_build_shows_the_pause_reason_and_the_run_total(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.agent_stop(
        ctx["oracle_id"],
        tokens={
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_tokens": 100,
            "cache_write_tokens": 7,
        },
    )
    ledger.agent_stop(
        ctx["manager"]["agent_id"],
        tokens={"input_tokens": 1, "output_tokens": 2, "cache_write_tokens": 3},
    )
    ledger.run_pause("oracle", ctx["oracle_id"], "the API key is missing")

    text = ledger.report_build("oracle", ctx["oracle_id"])["text"]
    assert "Outcome: paused" in text
    assert "Paused: the API key is missing" in text
    assert "cache_write=7" in text
    assert "Run total: tokens in=11 out=7 cache_read=100 cache_write=10" in text
    assert "Duration: " in text and " so far" in text
    assert ", cost " in text
    assert "Costs are at list prices" in text


def test_report_cost_uses_list_prices_per_model() -> None:
    from swarm_ledger import pricing, report

    tokens = {
        "input_tokens": 1_000_000,
        "output_tokens": 1_000_000,
        "cache_read_tokens": 1_000_000,
        "cache_write_tokens": 1_000_000,
    }
    assert pricing.estimate("sonnet", tokens) == 2.0 + 10.0 + 0.10 + 4.0
    assert pricing.estimate("claude-haiku-4-5", tokens) == 1.0 + 5.0 + 0.10 + 2.0
    assert pricing.estimate(None, tokens) is None
    usage = {
        "input_tokens": 1_000_000,
        "cache_creation_input_tokens": 2_000_000,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 1_000_000,
            "ephemeral_1h_input_tokens": 1_000_000,
        },
    }
    assert pricing.response_cost("claude-opus-5-5", usage) == 4.0 + 5.0 + 8.0
    million = {"input_tokens": 1_000_000}
    for model, rate in (
        ("claude-fable-5-2", 8.0),
        ("claude-mythos-5-2", 8.0),
        ("claude-fable-5-1", 10.0),
        ("claude-fable-5", 10.0),
        ("claude-fable-5-9", 8.0),  # no row yet: the family's newest
        ("fable", 8.0),
        ("claude-opus-5-5", 4.0),
        ("claude-opus-5", 5.0),
        ("claude-opus-4-8", 5.0),
        ("claude-opus-4-1-20250805", 15.0),
        ("claude-opus-4-20250514", 15.0),
        ("claude-sonnet-5", 2.0),
        ("claude-sonnet-4-5-20250929", 3.0),
        ("claude-haiku-5-5", 0.10),
        ("haiku", 0.10),
        ("claude-haiku-4-5-20251001", 1.0),
    ):
        assert pricing.estimate(model, million) == rate, model
    read = {"cache_read_tokens": 1_000_000}
    assert pricing.estimate("claude-fable-5", read) == 1.0
    assert pricing.estimate("claude-fable-5-1", read) == 0.25
    assert pricing.estimate("claude-sonnet-5", read) == 0.20
    assert pricing.estimate("claude-sonnet-5-5", read) == 0.10
    # Haiku 5.5 prices a request whose prompt is over 100,000 tokens at its higher row.
    short = {"input_tokens": 60_000, "cache_read_input_tokens": 40_000, "output_tokens": 1_000}
    long = {"input_tokens": 60_000, "cache_read_input_tokens": 40_001, "output_tokens": 1_000}
    assert pricing.response_cost("claude-haiku-5-5", short) == pytest.approx(
        (60_000 * 0.10 + 40_000 * 0.01 + 1_000 * 0.50) / 1e6
    )
    assert pricing.response_cost("claude-haiku-5-5", long) == pytest.approx(
        (60_000 * 0.50 + 40_001 * 0.05 + 1_000 * 2.50) / 1e6
    )
    assert pricing.response_cost("claude-haiku-4-5", long) == pytest.approx(
        (60_000 * 1.0 + 40_001 * 0.10 + 1_000 * 5.0) / 1e6
    )
    assert report._duration("2026-09-25T02:00:00.000Z", "2026-09-25T02:35:10.000Z") == "35m 10s"
    assert report._duration("2026-09-25T02:00:00.000Z", "2026-09-25T03:05:00.000Z") == "1h 5m"


def test_report_times_a_phase_from_its_first_manager_start(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE phases SET started_at = '2026-09-25T06:00:00.000Z', "
            "ended_at = '2026-09-25T06:16:00.000Z' WHERE phase_id = ?",
            (ctx["phase_id"],),
        )
        conn.execute(
            "UPDATE agents SET started_at = '2026-09-25T06:10:00.000Z' WHERE agent_id = ?",
            (ctx["manager"]["agent_id"],),
        )
    text = ledger.report_build("oracle", ctx["oracle_id"])["text"]
    assert "## Phase: p1-phase-1 (working, 6m 0s)" in text


@pytest.mark.parametrize("given", ["None", "null", "", "  "])
def test_claim_file_reads_a_text_null_test_path_as_no_test_file(ledger: Ledger, given: str) -> None:
    ctx = bootstrap_module(ledger)
    claimed = ledger.claim_file(
        "lead-p1-module-1",
        ctx["lead"]["agent_id"],
        "pkg/__init__.py",
        given,
        "coder-p1-module-1-c1",
    )
    assert claimed["test_path"] is None


def test_directive_command_records_a_directive_for_the_live_run(
    ledger: Ledger, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_ledger import directive, env

    bootstrap_module(ledger)
    monkeypatch.setenv(env.DB_PATH_VAR, str(ledger.repo_root / ".sentinel-swarm" / "ledger.db"))
    code = directive.main(["--repo", str(ledger.repo_root), "--sender", "alex", "Skip docs."])

    assert code == 0
    row = json.loads(capsys.readouterr().out)
    assert (row["source"], row["sender_name"], row["body"]) == ("skill", "alex", "Skip docs.")
    assert [d["directive_id"] for d in ledger.run_status("oracle", "sess-1")["directives"]] == [
        row["directive_id"]
    ]


def test_directive_command_fails_without_a_live_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_ledger import directive, env

    monkeypatch.setenv(env.DB_PATH_VAR, str(tmp_path / "ledger.db"))
    assert directive.main(["--repo", str(tmp_path), "Skip docs."]) == 1
    assert "no active run" in capsys.readouterr().err


def test_run_start_records_the_oracles_effort(ledger: Ledger) -> None:
    started = ledger.run_start(prd="Build X", session_id="sess-1")
    assert started["oracle"]["effort"] == ledger.settings.effort["oracle"]


def test_directive_reply_to_resolves_an_open_directive_with_no_outcome_yet(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    asked = ledger.directive_submit("user_chat", "alex", "Rename the CLI flag?")
    assert (asked["state"], asked["outcome"]) == ("open", None)

    reply = ledger.directive_submit(
        "user_chat", "alex", "Yes, rename it.", reply_to=asked["directive_id"]
    )

    parent = ledger.conn.execute(
        "SELECT * FROM directives WHERE directive_id = ?", (asked["directive_id"],)
    ).fetchone()
    assert parent["state"] == "resolved"
    assert parent["outcome"] is None
    assert parent["resolved_at"] is not None
    assert reply["reply_to"] == asked["directive_id"]


def test_directive_reply_to_leaves_a_resolved_directive_alone(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    asked = ledger.directive_submit("user_chat", "alex", "Add a CLI?")
    ledger.directive_resolve("oracle", ctx["oracle_id"], asked["directive_id"], "declined", "No.")

    # A reply naming an already-resolved directive touches nothing on that row; state
    # = 'open' is required, so the UPDATE is a no-op and the reply is just recorded.
    ledger.directive_submit("user_chat", "alex", "Are you sure?", reply_to=asked["directive_id"])
    parent = ledger.conn.execute(
        "SELECT * FROM directives WHERE directive_id = ?", (asked["directive_id"],)
    ).fetchone()
    assert (parent["state"], parent["outcome"]) == ("resolved", "declined")


def test_directive_submit_accepts_the_new_snake_case_sources(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    submitted = ledger.directive_submit("outside_session", "ci", "New spelling.")
    assert submitted["source"] == "outside_session"


def test_override_grant_refuses_a_target_that_names_the_oracle(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    with pytest.raises(LedgerError, match="must not grant itself"):
        ledger.override_grant(
            "oracle", ctx["oracle_id"], "write", "oracle", "src/a.py", "self-serve"
        )


def test_override_grant_still_allows_a_non_oracle_target(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    granted = ledger.override_grant(
        "oracle", ctx["oracle_id"], "write", "coder-1", "src/a.py", "urgent fix"
    )
    assert granted["target_agent_name"] == "coder-1"


# -- A replacement parent reaches the children of the agent it replaced -------------------------


def _replace_manager(
    ledger: Ledger,
    ctx: dict,
    name: str,
    new_id: str,
    phase_id: int | None = None,
    replaces: str | None = None,
) -> None:
    ledger.agent_release("oracle", ctx["oracle_id"], ctx["manager"]["agent_id"])
    ledger.brief_create(
        "oracle",
        ctx["oracle_id"],
        name,
        "manager",
        "opus",
        "Own the phase.",
        phase_id=phase_id or ctx["phase_id"],
        replaces=replaces,
    )
    register_agent(ledger, new_id, "manager", parent_agent_id=ctx["oracle_id"])
    ledger.brief_ack(name, new_id)


def _other_phase(ledger: Ledger, ctx: dict) -> tuple[str, int]:
    phase = ledger.phase_add("oracle", ctx["oracle_id"], "phase-2")
    ledger.phase_update("oracle", ctx["oracle_id"], phase["phase_id"], "unlocked")
    return f"mgr-{phase['name']}", phase["phase_id"]


def _parent_of(ledger: Ledger, agent_id: str) -> str:
    row = ledger.conn.execute(
        "SELECT parent_agent_id FROM agents WHERE agent_id = ?", (agent_id,)
    ).fetchone()
    return row["parent_agent_id"]


def test_a_replacement_manager_reaches_the_live_lead_of_the_one_it_replaced(
    ledger: Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET session_name = 'host-r1-' || name WHERE agent_id IN (?, ?)",
            (lead_id, ctx["manager"]["agent_id"]),
        )

    _replace_manager(ledger, ctx, "mgr-p1-phase-1", "mgr-agent-2")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET session_name = 'host-r1-mgr-p1-phase-1' WHERE agent_id = ?",
            ("mgr-agent-2",),
        )

    assert _parent_of(ledger, lead_id) == "mgr-agent-2"
    lead_brief = ledger.conn.execute(
        "SELECT parent_agent_id FROM briefs WHERE child_name = 'lead-p1-module-1'"
    ).fetchone()
    assert lead_brief["parent_agent_id"] == "mgr-agent-2"

    posted = ledger.message_post(
        "mgr-p1-phase-1", "mgr-agent-2", "lead-p1-module-1", "go on", type="change"
    )
    assert posted["to_name"] == "lead-p1-module-1"
    ledger.message_post("lead-p1-module-1", lead_id, "mgr-p1-phase-1", "back", type="change")

    to_lead = {"session_id": "mgr-agent-2", "tool_input": {"to": "host-r1-lead-p1-module-1"}}
    assert events.handle_pre_send_message(ledger, to_lead) is None
    to_manager = {"session_id": lead_id, "tool_input": {"to": "host-r1-mgr-p1-phase-1"}}
    assert events.handle_pre_send_message(ledger, to_manager) is None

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
    result = ledger.agent_resume("mgr-p1-phase-1", "mgr-agent-2", "lead-p1-module-1")
    assert result["reachable"] is True
    assert ["--resume", lead_id] == next(a for a in resumed if a[0] == "--resume")[:2]


def test_a_brief_that_names_replaces_moves_the_children_of_a_differently_named_agent(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    old_id = ctx["manager"]["agent_id"]
    name, phase_id = _other_phase(ledger, ctx)
    _replace_manager(ledger, ctx, name, "mgr-agent-2", phase_id, replaces=old_id)

    assert _parent_of(ledger, ctx["lead"]["agent_id"]) == "mgr-agent-2"
    briefs = ledger.conn.execute(
        "SELECT DISTINCT parent_agent_id FROM briefs WHERE child_role = 'lead'"
    ).fetchall()
    assert [b["parent_agent_id"] for b in briefs] == ["mgr-agent-2"]


def test_a_new_agent_with_another_name_leaves_the_released_agents_children_alone(
    ledger: Ledger,
) -> None:
    ctx = bootstrap_module(ledger)
    name, phase_id = _other_phase(ledger, ctx)
    _replace_manager(ledger, ctx, name, "mgr-agent-2", phase_id)

    assert _parent_of(ledger, ctx["lead"]["agent_id"]) == ctx["manager"]["agent_id"]


def test_replaces_must_name_an_ended_agent_of_the_childs_role(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    name, phase_id = _other_phase(ledger, ctx)

    def brief(replaces: str) -> dict:
        return ledger.brief_create(
            "oracle",
            ctx["oracle_id"],
            name,
            "manager",
            "opus",
            "Own phase-2.",
            phase_id=phase_id,
            replaces=replaces,
        )

    with pytest.raises(LedgerError, match="still live; release it first"):
        brief(ctx["manager"]["agent_id"])
    ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], ctx["lead"]["agent_id"])
    with pytest.raises(LedgerError, match="a lead, not a manager"):
        brief(ctx["lead"]["agent_id"])
    with pytest.raises(LedgerError, match="no agent of this run"):
        brief("nobody")


def test_the_oracle_releases_an_agent_whose_parent_has_ended(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_id = ctx["lead"]["agent_id"]
    with pytest.raises(LedgerError, match="is not the parent"):
        ledger.agent_release("oracle", ctx["oracle_id"], lead_id)

    ledger.agent_release("oracle", ctx["oracle_id"], ctx["manager"]["agent_id"])
    released = ledger.agent_release("oracle", ctx["oracle_id"], lead_id)
    assert released["state"] == "released"


def test_only_the_oracle_releases_an_orphan(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    ledger.brief_create(
        "mgr-p1-phase-1",
        ctx["manager"]["agent_id"],
        "lead-p1-module-2",
        "lead",
        "sonnet",
        "Own module-2.",
        module_id=_second_module(ledger, ctx),
    )
    register_agent(ledger, "lead-agent-2", "lead", parent_agent_id=ctx["manager"]["agent_id"])
    ledger.brief_ack("lead-p1-module-2", "lead-agent-2")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET state = 'released', ended_at = '2026-01-01T00:00:00.000Z' "
            "WHERE agent_id = ?",
            (ctx["lead"]["agent_id"],),
        )
        conn.execute(
            "UPDATE agents SET parent_agent_id = ? WHERE agent_id = ?",
            (ctx["lead"]["agent_id"], "lead-agent-2"),
        )

    with pytest.raises(LedgerError, match="is not the parent"):
        ledger.agent_release("mgr-p1-phase-1", ctx["manager"]["agent_id"], "lead-agent-2")


def test_a_default_brief_model_is_the_selected_model_over_the_role_file(ledger: Ledger) -> None:
    ctx = bootstrap_module(ledger)
    lead_file = ledger.repo_root / ".claude" / "agents" / "swarm-lead.md"
    lead_file.parent.mkdir(parents=True, exist_ok=True)
    lead_file.write_text("---\nname: swarm-lead\nmodel: haiku\n---\n", encoding="utf-8")
    module = ledger.module_add("mgr-p1-phase-1", "mgr-agent", ctx["phase_id"], "other")
    ledger.settings.models["lead"] = ["sonnet"]

    ledger.brief_create(
        "mgr-p1-phase-1",
        "mgr-agent",
        "lead-p1-other",
        "lead",
        "default",
        "Own other.",
        module_id=module["module_id"],
    )

    row = ledger.conn.execute("SELECT model FROM briefs WHERE child_name = 'lead-p1-other'")
    assert row.fetchone()["model"] == "sonnet"
