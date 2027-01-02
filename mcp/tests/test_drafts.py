from __future__ import annotations

from pathlib import Path

import pytest
from helpers import as_session, spawn_coder
from test_hooks import _bootstrap, host

from swarm_ledger.db import migrate, write_tx
from swarm_ledger.hooks import events
from swarm_ledger.identity import ROLE_TOOLS, LedgerError
from swarm_ledger.ledger import Ledger

pytestmark = pytest.mark.usefixtures("claude_sessions")
__all__ = ["host"]

LEAD = ("lead-p1-module-1", "lead-agent")
Team = tuple[dict, tuple[str, str]]
CONTENT = "def one():\n    return 1\n\n\ndef two():\n    return 2\n"


def _coder(ledger: Ledger, ctx: dict, n: int = 1) -> tuple[str, str]:
    name = f"coder-p1-module-1-{n}"
    agent = spawn_coder(ledger, ctx, name, f"src/c{n}.py", f"tests/test_c{n}.py")
    as_session(ledger, agent["agent_id"], f"host-r1-{name}")
    ledger.mod_session(agent["agent_id"])
    return name, agent["agent_id"]


@pytest.fixture
def team(ledger: Ledger) -> tuple[dict, tuple[str, str]]:
    ctx = _bootstrap(ledger)
    return ctx, _coder(ledger, ctx)


def _file(ledger: Ledger, rel: str = "src/c1.py") -> Path:
    return ledger.repo_root / rel


def _row(ledger: Ledger, path: str = "src/c1.py") -> dict:
    return dict(ledger.conn.execute("SELECT * FROM files WHERE path = ?", (path,)).fetchone())


def _write(ledger: Ledger, coder: tuple[str, str], content: str, path: str = "src/c1.py") -> dict:
    data = {
        "session_id": coder[1],
        "tool_name": "Write",
        "tool_input": {"file_path": str(_file(ledger, path)), "content": content},
    }
    return events.handle_pre_write(ledger, data) or {}


def _expanded(result: dict) -> str:
    output = result["hookSpecificOutput"]
    assert "permissionDecision" not in output
    return output["updatedInput"]["content"]


def _denied(result: dict) -> str:
    output = result["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "updatedInput" not in output
    return output["permissionDecisionReason"]


# -- save ----------------------------------------------------------------------------------------


def test_a_saved_draft_writes_no_file(ledger: Ledger, team: Team) -> None:
    _, coder = team

    saved = ledger.draft_save(*coder, str(_file(ledger)), CONTENT)

    assert saved == {"draft_id": saved["draft_id"], "path": "src/c1.py", "lines": 6}
    assert not _file(ledger).exists()


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("src/other.py", "is owned by"),
        ("../outside.py", "outside the repo"),
        (".sentinel-swarm/x.py", "records folder"),
    ],
)
def test_a_draft_of_a_path_the_caller_cannot_write_is_refused(
    ledger: Ledger, team: Team, path: str, reason: str
) -> None:
    _, coder = team
    with pytest.raises(LedgerError, match=reason):
        ledger.draft_save(*coder, path, CONTENT)


def test_only_a_coder_saves_a_draft(ledger: Ledger, team: Team) -> None:
    with pytest.raises(LedgerError, match="may not call this"):
        ledger.draft_save(*LEAD, "src/c1.py", CONTENT)


# -- get -----------------------------------------------------------------------------------------


def test_another_agent_of_the_run_reads_a_draft_whole_or_in_part(
    ledger: Ledger, team: Team
) -> None:
    _, coder = team
    draft = ledger.draft_save(*coder, "src/c1.py", CONTENT)["draft_id"]

    whole = ledger.draft_get(*LEAD, draft)
    part = ledger.draft_get(*LEAD, draft, from_line=5, to_line=6)

    assert whole == {
        "draft_id": draft,
        "path": "src/c1.py",
        "lines": 6,
        "from_line": 1,
        "to_line": 6,
        "text": CONTENT.rstrip("\n"),
    }
    assert part["text"] == "def two():\n    return 2"
    assert (part["from_line"], part["to_line"]) == (5, 6)


def test_a_long_draft_comes_back_in_bounded_parts(ledger: Ledger, team: Team) -> None:
    _, coder = team
    content = "".join(f"line {n:04} {'x' * 90}\n" for n in range(1, 301))
    draft = ledger.draft_save(*coder, "src/c1.py", content)["draft_id"]

    first = ledger.draft_get(*LEAD, draft)
    assert len(first["text"]) <= 20_000
    assert first["next_from_line"] == first["to_line"] + 1
    rest = ledger.draft_get(*LEAD, draft, from_line=first["next_from_line"])

    assert "next_from_line" not in rest
    assert f"{first['text']}\n{rest['text']}\n" == content


def test_one_line_over_the_bound_is_cut(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = ledger.draft_save(*coder, "src/c1.py", "y" * 50_000)["draft_id"]

    got = ledger.draft_get(*LEAD, draft)

    assert len(got["text"]) == 20_000
    assert got["cut"] is True


@pytest.mark.parametrize(("start", "end"), [(0, None), (3, 2), (7, None)])
def test_a_bad_line_range_is_refused(
    ledger: Ledger, team: Team, start: int, end: int | None
) -> None:
    _, coder = team
    draft = ledger.draft_save(*coder, "src/c1.py", CONTENT)["draft_id"]
    with pytest.raises(LedgerError, match="from_line"):
        ledger.draft_get(*LEAD, draft, from_line=start, to_line=end)


def test_a_draft_of_another_run_is_not_read(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = ledger.draft_save(*coder, "src/c1.py", CONTENT)["draft_id"]
    with write_tx(ledger.conn) as conn:
        other = conn.execute("INSERT INTO runs (state) VALUES ('finished')").lastrowid
        conn.execute("UPDATE drafts SET run_id = ? WHERE draft_id = ?", (other, draft))

    with pytest.raises(LedgerError, match="no draft"):
        ledger.draft_get(*LEAD, draft)


# -- write ---------------------------------------------------------------------------------------


def _draft(ledger: Ledger, coder: tuple[str, str], path: str = "src/c1.py") -> int:
    return ledger.draft_save(*coder, path, CONTENT)["draft_id"]


def test_a_write_of_a_draft_id_gets_the_drafts_text(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = _draft(ledger, coder)

    result = _write(ledger, coder, f"draft:{draft}")

    assert result["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse",
        "updatedInput": {"file_path": str(_file(ledger)), "content": CONTENT},
    }
    assert not _file(ledger).exists()


@pytest.mark.parametrize("content", ["draft:1\n", " draft:1", "see draft:1", "draft:x", CONTENT])
def test_other_content_is_left_as_it_is(ledger: Ledger, team: Team, content: str) -> None:
    _, coder = team
    _draft(ledger, coder)

    assert _write(ledger, coder, content) == {}


def test_a_draft_id_that_does_not_exist_is_refused(ledger: Ledger, team: Team) -> None:
    _, coder = team
    assert "no draft 7" in _denied(_write(ledger, coder, "draft:7"))


def test_a_draft_of_another_run_is_not_written(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = _draft(ledger, coder)
    with write_tx(ledger.conn) as conn:
        other = conn.execute("INSERT INTO runs (state) VALUES ('finished')").lastrowid
        conn.execute("UPDATE drafts SET run_id = ? WHERE draft_id = ?", (other, draft))

    assert "no draft" in _denied(_write(ledger, coder, f"draft:{draft}"))


def test_another_agents_draft_is_refused(ledger: Ledger, team: Team) -> None:
    ctx, coder = team
    other = _coder(ledger, ctx, 2)
    draft = _draft(ledger, coder)

    result = _write(ledger, other, f"draft:{draft}", "src/c2.py")

    assert "another agent" in _denied(result)


def test_a_draft_goes_only_to_its_own_path(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = _draft(ledger, coder)

    result = _write(ledger, coder, f"draft:{draft}", "tests/test_c1.py")

    assert "is for src/c1.py" in _denied(result)


@pytest.mark.parametrize("before", [None, "old\n"])
def test_a_file_changed_since_the_save_is_refused(
    ledger: Ledger, team: Team, before: str | None
) -> None:
    _, coder = team
    _file(ledger).parent.mkdir(parents=True, exist_ok=True)
    if before is not None:
        _file(ledger).write_text(before, encoding="utf-8")
    draft = _draft(ledger, coder)
    _file(ledger).write_text("newer\n", encoding="utf-8")

    assert "changed since" in _denied(_write(ledger, coder, f"draft:{draft}"))


def test_a_draft_already_written_is_not_written_again(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = _draft(ledger, coder)
    content = _expanded(_write(ledger, coder, f"draft:{draft}"))
    _file(ledger).parent.mkdir(parents=True, exist_ok=True)
    _file(ledger).write_bytes(content.encode())

    assert "changed since" in _denied(_write(ledger, coder, f"draft:{draft}"))


def test_the_write_gate_refuses_before_the_draft_is_expanded(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = _draft(ledger, coder)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET released_at = '2026-01-01' WHERE path = 'src/c1.py'")

    assert "is owned by nobody" in _denied(_write(ledger, coder, f"draft:{draft}"))


def test_a_write_under_an_override_expands_the_draft(ledger: Ledger, team: Team) -> None:
    ctx, coder = team
    draft = _draft(ledger, coder)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET released_at = '2026-01-01' WHERE path = 'src/c1.py'")
    ledger.override_grant("oracle", ctx["oracle_id"], "write", coder[0], "src/c1.py", "because")

    assert _expanded(_write(ledger, coder, f"draft:{draft}")) == CONTENT


# -- messages, roles, schema ---------------------------------------------------------------------


def test_a_draft_record_reads_as_applied_once_the_file_holds_its_text(
    ledger: Ledger, team: Team
) -> None:
    _, coder = team
    draft = _draft(ledger, coder)
    _file(ledger).parent.mkdir(parents=True, exist_ok=True)
    _file(ledger).write_bytes(CONTENT.encode())
    ledger.message_post(*coder, LEAD[0], "done", "done", [f"draft:{draft}"])

    [message] = ledger.message_inbox(*LEAD)["messages"]

    assert message["records"][0]["applied"] is True


def test_a_message_record_gives_the_reader_the_drafts_facts(ledger: Ledger, team: Team) -> None:
    _, coder = team
    draft = ledger.draft_save(*coder, "src/c1.py", CONTENT)["draft_id"]
    ledger.message_post(*coder, LEAD[0], "check it", "question", [f"draft:{draft}"])

    [message] = ledger.message_inbox(*LEAD)["messages"]

    assert message["records"] == [
        {"record": f"draft:{draft}", "path": "src/c1.py", "lines": 6, "applied": False}
    ]
    assert "def one" not in repr(message)


def test_the_roles_that_hold_each_draft_tool() -> None:
    def holders(tool: str) -> set[str]:
        return {role for role, tools in ROLE_TOOLS.items() if tool in tools}

    assert holders("draft_save") == {"coder"}
    assert holders("draft_get") == {"oracle", "manager", "lead", "coder"}


def test_an_older_ledger_gains_the_drafts_table(ledger: Ledger, team: Team) -> None:
    _, coder = team
    ledger.conn.execute("DROP TABLE drafts")
    ledger.conn.execute("PRAGMA user_version = 0")

    migrate(ledger.conn)

    assert ledger.draft_save(*coder, "src/c1.py", CONTENT)["draft_id"] == 1
