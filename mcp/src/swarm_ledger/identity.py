from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

ROLES = ("oracle", "manager", "lead", "coder", "driver")
HOOK_FALLBACK = "hook_fallback"
SERVER_RESTART = "server_restart"
SERVER_RESTART_LIMIT = 3
SERVER_RESTART_COOLDOWN_S = 60
ROLE_RANK = {"coder": 0, "lead": 1, "manager": 2, "oracle": 3}

_CHILD_ROLES: dict[str, tuple[str, ...]] = {
    "oracle": ("manager", "driver"),
    "manager": ("lead",),
    "lead": ("coder",),
}

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
IDENTITY_FREE_TOOLS = frozenset(
    {"ledger_info", "brief_get", "who_owns", "directive_submit", "events"}
)
PRE_BIND_TOOLS = IDENTITY_FREE_TOOLS | {"brief_ack"}
_CHANGE_REQUEST_TOOLS = frozenset({"cr_open", "cr_accept", "cr_complete", "cr_verify", "cr_list"})

ROLE_TOOLS: dict[str, frozenset[str]] = {
    "oracle": frozenset(
        {
            "ledger_info",
            "draft_get",
            "message_post",
            "test_run_get",
            "run_start",
            "run_status",
            "run_pause",
            "phase_resume",
            "run_finish",
            "profile_set",
            "repo_check",
            "repo_branch_create",
            "guidelines_set",
            "guidelines_get",
            "phase_add",
            "phase_update",
            "plan_unlocked",
            "brief_create",
            "brief_get",
            "agent_spawn",
            "agent_resume",
            "agent_release",
            "message_inbox",
            "directive_submit",
            "directive_inbox",
            "directive_ack",
            "directive_resolve",
            "user_ask",
            "override_grant",
            "issue_open",
            "issue_list",
            "issue_close",
            "idea_record",
            "events",
            "tests_run",
            "graph_upsert",
            "phase_review",
            "agreement_decide",
            "departure_record",
            "departure_decide",
            "shortfall_record",
            "status_tree",
            "report_build",
            "analytics_query",
            "drive_request",
            "drive_unavailable",
            "run_close",
            "file_accept_incomplete",
            *_CHANGE_REQUEST_TOOLS,
        }
    ),
    "manager": frozenset(
        {
            "ledger_info",
            "draft_get",
            "test_run_get",
            "run_status",
            "guidelines_get",
            "phase_update",
            "module_add",
            "brief_create",
            "brief_get",
            "brief_ack",
            "agent_spawn",
            "agent_resume",
            "agent_release",
            "claim_file",
            "who_owns",
            "message_post",
            "message_inbox",
            "issue_open",
            "issue_list",
            "issue_close",
            "idea_record",
            "issue_escalate",
            "tests_run",
            "module_review",
            "handoff_diff",
            "deferral_propose",
            "agreement_decide",
            "departure_record",
            "departure_decide",
            "shortfall_record",
            "status_tree",
            *_CHANGE_REQUEST_TOOLS,
        }
    ),
    "lead": frozenset(
        {
            "ledger_info",
            "draft_get",
            "test_run_get",
            "run_status",
            "guidelines_get",
            "brief_create",
            "brief_get",
            "brief_ack",
            "agent_spawn",
            "agent_resume",
            "agent_release",
            "claim_file",
            "file_move",
            "release_file",
            "wait_for",
            "message_post",
            "message_inbox",
            "issue_list",
            "issue_close",
            "tests_run",
            "graph_upsert",
            "score_record",
            "review_compare",
            "handoff_diff",
            "approve",
            "return_work",
            "attempt_record",
            "accept_incomplete",
            "deferral_propose",
            "agreement_decide",
            "departure_record",
            "departure_decide",
            "shortfall_record",
            "status_tree",
            *_CHANGE_REQUEST_TOOLS,
        }
    ),
    "coder": frozenset(
        {
            "ledger_info",
            "draft_save",
            "draft_get",
            "test_run_get",
            "brief_get",
            "brief_ack",
            "guidelines_get",
            "who_owns",
            "wait_for",
            "agent_resume",
            "message_post",
            "message_inbox",
            "tests_run",
            "graph_upsert",
            "score_record",
            "handoff_submit",
            "file_delete",
            "version_restore",
            "issue_open",
            "issue_list",
            "idea_record",
            "deferral_propose",
            "departure_record",
            "shortfall_record",
            *_CHANGE_REQUEST_TOOLS,
        }
    ),
    "driver": frozenset(
        {
            "ledger_info",
            "brief_get",
            "brief_ack",
            "guidelines_get",
            "agent_resume",
            "message_inbox",
            "drive_issue",
            "drive_checkin",
            "drive_done",
            "drive_unavailable",
        }
    ),
}


class LedgerError(Exception):
    pass


class SpawnDeferred(LedgerError):
    # A spawn refused for a reason that clears by itself: a pause or a parallelism cap. A
    # queued spawn waits for it; any other refusal drops the queued spawn.
    pass


class ResumeDeferred(LedgerError):
    # A resume that waits for free memory. The agent stays parked and a later pass retries.
    pass


class NoConversation(LedgerError):
    # A resume with no session id left whose transcript exists: nothing can be resumed.
    pass


class ResumeClaimed(LedgerError):
    # A resume that another actor already carries out, or that the session's state makes moot.
    pass


@contextmanager
def ledger_errors() -> Iterator[None]:
    try:
        yield
    except ValueError as exc:
        raise LedgerError(str(exc)) from exc


@dataclass
class Caller:
    agent_id: str
    name: str
    role: str
    run_id: int | None
    phase_id: int | None
    module_id: int | None
    file_id: int | None
    parent_agent_id: str | None


def caller_of(agent: sqlite3.Row | dict) -> Caller:
    return Caller(
        agent_id=agent["agent_id"],
        name=agent["name"],
        role=agent["role"],
        run_id=agent["run_id"],
        phase_id=agent["phase_id"],
        module_id=agent["module_id"],
        file_id=agent["file_id"],
        parent_agent_id=agent["parent_agent_id"],
    )


def parent_chain(conn: sqlite3.Connection, agent_id: str | None) -> Iterator[sqlite3.Row]:
    seen: set[str] = set()
    while agent_id is not None and agent_id not in seen:
        row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        if row is None:
            return
        seen.add(agent_id)
        yield row
        agent_id = row["parent_agent_id"]


def child_roles_of(role: str) -> tuple[str, ...]:
    return _CHILD_ROLES.get(role, ())


def resolve(conn: sqlite3.Connection, caller: str, agent_id: str | None) -> Caller:
    if not agent_id:
        raise LedgerError("agent_id is required")
    row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
    if row is None:
        raise LedgerError(f"no agent is registered for agent_id {agent_id!r}")
    if row["ended_at"] is not None:
        raise LedgerError(f"agent {agent_id!r} has already ended")
    if row["name"] != caller:
        raise LedgerError(f"caller {caller!r} does not match agent_id {agent_id!r}")
    return caller_of(row)


def require_role(c: Caller, *roles: str) -> None:
    if c.role not in roles:
        raise LedgerError(f"role {c.role!r} may not call this; requires one of {roles}")


def require_run(c: Caller, *roles: str) -> int:
    require_role(c, *roles)
    if c.run_id is None:
        raise LedgerError(f"{c.name!r} has no run")
    return c.run_id


def unbound_reason(name: str) -> str:
    return (
        f"you are not bound to the ledger yet: call brief_ack(caller={name!r}). "
        "No other ledger tool works until it succeeds"
    )


# The calls that bind a session to the ledger: a session the mod never checked in for would run
# its role ungated.
MOD_CHECKED_TOOLS = frozenset({"run_start", "brief_ack"})


def require_bound(conn: sqlite3.Connection, tool: str, agent_id: str | None) -> None:
    if not agent_id or tool in PRE_BIND_TOOLS:
        return
    row = conn.execute(
        "SELECT name, role, state FROM agents WHERE agent_id = ? AND ended_at IS NULL",
        (agent_id,),
    ).fetchone()
    if row is not None and row["role"] in ROLES and row["state"] == "registered":
        raise LedgerError(unbound_reason(row["name"]))


def require_mod_session(conn: sqlite3.Connection, tool: str, session_id: str | None) -> None:
    if tool not in MOD_CHECKED_TOOLS:
        return
    if (
        session_id
        and conn.execute(
            "SELECT 1 FROM mod_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    ):
        return
    raise LedgerError(
        f"{tool} refuses session {session_id!r}: the sentinel-swarm mod never checked in for "
        "it, so no hook gates this session. Run claude plugin list in the repo: sentinel-swarm "
        "must show enabled, not failed to load. Fix that, then start the session again"
    )


def require_role_tool(conn: sqlite3.Connection, tool: str, agent_id: str | None) -> None:
    if not agent_id:
        return
    row = conn.execute(
        "SELECT role FROM agents WHERE agent_id = ? AND ended_at IS NULL", (agent_id,)
    ).fetchone()
    if row is None or tool in ROLE_TOOLS.get(row["role"], frozenset()):
        return
    raise LedgerError(f"the {row['role']} role may not call {tool}")
