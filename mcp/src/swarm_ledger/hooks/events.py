from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from .. import __version__, notify, permission, pricing, sessions, wake
from ..agentfiles import CODEBASE_KG_PLUGIN, plugin_installed
from ..clock import parse_stamp, stamp, utcnow
from ..db import ensure_git_exclude, write_tx
from ..identity import (
    HOOK_FALLBACK,
    IDENTITY_FREE_TOOLS,
    PRE_BIND_TOOLS,
    ROLES,
    LedgerError,
    caller_of,
    parent_chain,
    unbound_reason,
)
from ..ledger import Ledger
from ..queries import (
    latest_live_oracle,
    live_run,
    logical_state,
    submitted_handoffs,
    unread_count,
)
from ..settings import SHELL_OPERATORS, command_line
from ..transcript import SYNTHETIC_MODEL
from ..watchdog import MONITOR_CALL, REGISTER_GRACE, WATCH_COMMAND

_RECORDS_DIR = ".sentinel-swarm"
_DRAFT_CONTENT = re.compile(r"draft:([0-9]{1,18})")
_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
# Must equal SYNC_POST_TOOLS in hooks/register.tsx, which waits for post_any after these
# tools: the Stop hook and handoff_submit read what post_any records for them.
SYNC_POST_TOOLS = ("SendMessage", "PushNotification", "Monitor", *_WRITE_TOOLS)
FIRED_AT_KEY = "sentinel_swarm_fired_at"
TRANSPORT_KEY = "sentinel_swarm_transport"
_READONLY_GIT = frozenset({"status", "diff", "log", "show", "ls-files"})
# git reads a bare `git branch` argument as a branch to create unless a list-mode flag is
# present. Only exact long names pass, since git also accepts abbreviations such as `--del`.
# A listing runs only as words that bash, zsh and PowerShell all pass on as parsed: an
# escape, expansion, comment or doubled quote would change the arguments git gets. Windows
# PowerShell leaves a `"` inside single quotes unescaped, which splits the argument.
_BRANCH_QUOTED = r"""(?:"[^"\\$`“”„]+"|'[^'"\\‘’‚‛]+')"""
_BRANCH_COMMAND = re.compile(
    rf"\s*git\s+branch"
    rf"(?:[ \t]+(?:(?:--[a-z-]+=)?{_BRANCH_QUOTED}|[\w./*?=:@^~+{{}}\[\]-]+))*\s*"
)
_BRANCH_SHORT_FLAGS = re.compile(r"-[arvli]+")
_BRANCH_FLAGS = frozenset(
    {
        "--all",
        "--remotes",
        "--verbose",
        "--list",
        "--show-current",
        "--ignore-case",
        "--omit-empty",
        "--quiet",
        "--color",
        "--no-color",
        "--column",
        "--no-column",
        "--abbrev",
        "--no-abbrev",
        "--no-sort",
        "--no-format",
    }
)
_BRANCH_ATTACHED_FLAGS = frozenset({"--color", "--column", "--abbrev"})
_BRANCH_LIST_MODE = frozenset(
    {"--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
)
# git takes the next argument as the value of these, even one that starts with a dash.
_BRANCH_VALUE_FLAGS = frozenset(
    {"--sort", "--format", "--points-at", "--contains", "--no-contains", "--merged", "--no-merged"}
)
# bash, zsh and PowerShell must all give git the words that the hook parses, or a checked
# word can reach git as `--output`. A word that starts with a quote ends at its closing quote,
# because PowerShell splits off any text after it. Windows PowerShell also splits a
# single-quoted argument that holds `"` or ends in a backslash. An empty value may only
# end an `=` word, since PowerShell can drop an empty argument.
_GIT_QUOTED = r"""(?:'[^'"‘’‚‛]*[^'"‘’‚‛\\]'|"(?:[^"\\$`“”„]|\$(?=")|\\[^"$`])+")"""
_GIT_BARE = r"""(?:[^\s'"‘’‚‛“”„$`()\\]|\\[^\s'"\\$()])"""
_GIT_EMPTY = r"""(?:(?<==)(?:''|"")(?!\S))"""
_GIT_WORD = (
    rf"(?:{_GIT_QUOTED}|{_GIT_BARE}+(?:{_GIT_QUOTED}(?:{_GIT_BARE}+{_GIT_QUOTED})*{_GIT_BARE}*)?"
    rf"{_GIT_EMPTY}?)"
)
_GIT_COMMAND = re.compile(rf"\s*git(?:[ \t]+{_GIT_WORD})+\s*")
_QUOTED_SPAN = re.compile(rf"""''|""|{_GIT_QUOTED}""")
_TEST_NAME = re.compile(r"(?:::[A-Za-z0-9_.\-]+)+$")
# PowerShell's stop-parsing token and comma arrays.
_PWSH_REWRITTEN = re.compile(r"""(?<!\S)--%|,[-@"]""")
# The only braces that no shell expands or reads as a script block: `@{...}` and `^{...}`.
# PowerShell passes on the inner text as its own word, so a dash may start only a number.
_REF_BRACES = re.compile(r"[@^]\{(?:-\d+|/?\w*(?:\.\w+)*)\}")
# These never take the next word as a value, so a `--` after one still ends the options.
_NO_VALUE_FLAGS = frozenset(
    {"--cached", "--staged", "--stat", "--numstat", "--shortstat", "--name-only"}
    | {"--name-status", "--oneline", "--patch", "-p"}
)
_GIT_RM_FLAGS = frozenset({"-q", "--quiet", "--"})
_DELETE_COMMAND = re.compile(
    r"\s*(?:git\s+rm|rm|rmdir|rd|del|erase|remove-item|ri|unlink)(?![\w-])", re.IGNORECASE
)
_HOST_COMMAND_ROLES = frozenset({"coder", "manager"})
_POSIX = os.name != "nt"
_RUN_STATUS_ROLES = frozenset({"manager", "lead"})
_COMPACTING_ROLES = frozenset({"oracle", "manager", "lead"})
# Context a session adds after one compaction before the next is worth its cost.
_COMPACT_REGROWTH = 50_000
# Claude Code saves additionalContext over 10,000 characters to a file and shows the model
# only a 2,000-character preview, so the start calls must fit under the cap.
_START_CONTEXT_CAP = 9_500
_DRIVER_SUBAGENTS = frozenset(
    {"map-driver", "map-reviewer", "cartographer:map-driver", "cartographer:map-reviewer"}
)
_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_GAP_PATHS = 20
_CONTENT_LINE = re.compile(r"^((?:[A-Za-z]:)?[^:]+):\d+[:-]")
_PAUSE_HINT = "If the run is blocked on something only the user can fix, call run_pause(reason)."
_RESUMING = (
    "This session was just resumed, and the ledger has not matched it to its agent yet. "
    "Wait a few seconds, then make the same call again."
)
_WATCH_STALE = timedelta(seconds=60)
_WATCH_RENEW = timedelta(seconds=30)
_ARM_WATCHDOG = (
    f"Arm the watchdog before you stop: {MONITOR_CALL}. Re-arm it with the same call "
    "whenever it expires."
)


def _caller_id(data: dict) -> str | None:
    return data.get("agent_id") or data.get("session_id")


def _tool_input(data: dict) -> dict:
    return data.get("tool_input") or {}


def _active_run_row(ledger: Ledger) -> dict | None:
    row = live_run(ledger.conn)
    return dict(row) if row is not None else None


def _swarm_caller(ledger: Ledger, caller_id: str | None) -> dict | None:
    if not caller_id:
        return None
    row = ledger.conn.execute(
        "SELECT * FROM agents WHERE agent_id = ? AND ended_at IS NULL", (caller_id,)
    ).fetchone()
    if row is None or row["role"] not in ROLES:
        return None
    return dict(row)


def record_fallback(ledger: Ledger, data: dict, event_name: str) -> None:
    caller = _swarm_caller(ledger, data.get("session_id"))
    if caller is None:
        return
    ledger.conn.execute(
        "INSERT INTO agent_events (agent_id, from_state, to_state, reason) VALUES (?, ?, ?, ?)",
        (caller["agent_id"], caller["state"], HOOK_FALLBACK, event_name),
    )


def _data_caller(ledger: Ledger, data: dict) -> dict | None:
    return _swarm_caller(ledger, _caller_id(data))


def _gated_caller(ledger: Ledger, data: dict) -> dict | None:
    # A subagent's call carries the subagent's agent_id and its parent's session_id. The
    # ledger knows only the parent, so an unknown agent_id is gated as the session's agent.
    # Only the gates for write, shell and skill use this: pre_ledger stamps identity from
    # _caller_id, so a subagent is never stamped as its parent.
    caller = _data_caller(ledger, data)
    if caller is None and data.get("agent_id"):
        return _swarm_caller(ledger, data.get("session_id"))
    return caller


def repo_relative(ledger: Ledger, raw: str) -> str | None:
    if not raw:
        return None
    path = Path(raw)
    try:
        if not path.is_absolute():
            path = ledger.repo_root / path
        rel = path.resolve().relative_to(ledger.repo_root.resolve())
    except (OSError, ValueError):
        return None
    return rel.as_posix()


def _oracle_run_id(ledger: Ledger, caller_id: str | None) -> int | None:
    if not caller_id:
        return None
    row = ledger.conn.execute(
        "SELECT run_id FROM agents WHERE agent_id = ? AND role = 'oracle'", (caller_id,)
    ).fetchone()
    return row["run_id"] if row is not None else None


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _deny_unless_overridden(
    ledger: Ledger, caller: dict, kind: str, target: str, reason: str
) -> dict | None:
    if ledger.override_consume(caller["run_id"], kind, caller["name"], target):
        return None
    return _deny(reason)


def _claim_row(ledger: Ledger, caller: dict) -> sqlite3.Row | None:
    return ledger.conn.execute(
        "SELECT path, test_path FROM files WHERE file_id = ? AND released_at IS NULL",
        (caller["file_id"],),
    ).fetchone()


def _owned_paths(ledger: Ledger, caller: dict) -> list[str]:
    paths: list[str] = []
    for row in ledger.conn.execute(
        "SELECT path, test_path FROM files WHERE released_at IS NULL "
        "AND (file_id = ? OR source_file_id = ?) ORDER BY file_id",
        (caller["file_id"], caller["file_id"]),
    ):
        paths += [p for p in (row["path"], row["test_path"]) if p and p not in paths]
    return paths


def _deletable_paths(ledger: Ledger, caller: dict) -> list[str]:
    paths = _owned_paths(ledger, caller)
    for row in ledger.conn.execute(
        "SELECT path FROM file_moves WHERE file_id = ? ORDER BY path", (caller["file_id"],)
    ):
        if row["path"] not in paths:
            paths.append(row["path"])
    return paths


def _session_context(text: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }


def _compact_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _start_calls(ledger: Ledger, caller: dict) -> list[tuple[str, Callable[[], object]]]:
    name, agent_id = caller["name"], caller["agent_id"]
    info = {
        "name": "swarm-ledger",
        "version": __version__,
        "status": "ready",
        "repo_root": str(ledger.repo_root),
    }
    calls: list[tuple[str, Callable[[], object]]] = [
        ("ledger_info()", lambda: info),
        (
            f"brief_get(caller_name={name!r}, child_name={name!r})",
            lambda: ledger.brief_get(name, name),
        ),
        ("guidelines_get()", lambda: ledger.guidelines_get(name, agent_id)),
    ]
    if caller["role"] in _RUN_STATUS_ROLES:
        calls.append(("run_status()", lambda: ledger.run_status(name, agent_id)))
    return calls


def _start_context(ledger: Ledger, caller: dict) -> str:
    name, agent_id = caller["name"], caller["agent_id"]
    start_calls = _start_calls(ledger, caller)
    names = ", ".join(label.split("(")[0] for label, _ in start_calls)
    if caller["state"] == "registered":
        try:
            ledger.brief_ack(name, agent_id)
        except LedgerError as exc:
            return (
                f"The SessionStart hook called brief_ack(caller={name!r}) for you, and the "
                f"ledger refused it: {exc}. No other ledger tool works until brief_ack "
                f"succeeds. Call brief_ack(caller={name!r}) yourself once the cause is fixed, "
                f"then {names}."
            )
        head = f"The SessionStart hook bound you to the ledger with brief_ack(caller={name!r})."
    else:
        head = f"You are {name}, already bound to the ledger. Do not call brief_ack again."
    parts = [
        f"{head} It also made your start calls ({names}); their results follow. Do not "
        "repeat them now. Call brief_get again whenever your template says to re-read "
        "your brief."
    ]
    size = len(parts[0])
    brief_in = False
    for label, call in start_calls:
        try:
            line = f"{label} returned: {_compact_json(call())}"
            answered = True
        except LedgerError as exc:
            line = f"{label} was refused: {exc}"
            answered = False
        if size + len(line) + 1 > _START_CONTEXT_CAP:
            line = (
                f"{label} is left out: its result is {len(line)} characters, over the room "
                "left in this hook's context. Call it yourself."
            )
        elif answered and label.startswith("brief_get"):
            brief_in = True
        parts.append(line)
        size += len(line) + 1
    if brief_in:
        ledger.brief_read(agent_id, name)
    return "\n".join(parts)


def _oracle_context(ledger: Ledger, caller: dict) -> str:
    name = caller["name"]
    head = (
        f"You are {name}, the Oracle, already bound to the ledger; this conversation was "
        "compacted. Do not call brief_ack or run_start again."
    )
    try:
        status = _compact_json(ledger.run_status(name, caller["agent_id"]))
    except LedgerError as exc:
        return f"{head} run_status() was refused: {exc}"
    if len(head) + len(status) > _START_CONTEXT_CAP:
        return f"{head} Call run_status() before you continue."
    return f"{head} run_status() returned: {status}"


def handle_session_start(ledger: Ledger, data: dict) -> dict | None:
    if data.get(TRANSPORT_KEY) == "mod" and data.get("session_id"):
        ledger.mod_session(str(data["session_id"]))
    caller = _swarm_caller(ledger, data.get("session_id"))
    if caller is not None:
        if data.get("transcript_path"):
            ledger.agent_transcript(caller["agent_id"], str(data["transcript_path"]))
        compacted = data.get("source") == "compact"
        # A compaction between turns starts no turn, so no Stop would set the agent idle again.
        if caller["state"] == "idle" and not compacted:
            ledger.agent_active(caller["agent_id"], "session_start")
        if caller["role"] == "oracle":
            return _session_context(_oracle_context(ledger, caller)) if compacted else None
        return _session_context(_start_context(ledger, caller))

    parts: list[str] = []

    run = _active_run_row(ledger)
    if run is not None:
        oracle = ledger.conn.execute(
            "SELECT name FROM agents WHERE run_id = ? AND role = 'oracle' "
            "ORDER BY started_at DESC LIMIT 1",
            (run["run_id"],),
        ).fetchone()
        oracle_name = oracle["name"] if oracle is not None else "oracle"
        if run["state"] == "paused":
            reason = ledger.pause_reason(run["run_id"])
            parts.append(
                f"A paused run exists (run_id {run['run_id']}, Oracle {oracle_name!r}), "
                f"paused because: {reason}. The resume skill continues it."
            )
        else:
            parts.append(
                f"An active run exists (run_id {run['run_id']}, Oracle {oracle_name!r}). "
                "The resume skill continues it."
            )

    if not plugin_installed(ledger.repo_root, CODEBASE_KG_PLUGIN):
        parts.append(
            "codebase-kg is not enabled and installed for this repo; enable and install it, "
            "then run /sentinel-swarm:setup."
        )
    elif not (ledger.repo_root / "knowledge" / "code_graph.db").is_file():
        parts.append("knowledge/code_graph.db is missing; codebase-kg has not mapped this repo.")

    if ensure_git_exclude(ledger.repo_root):
        parts.append(f"Added {_RECORDS_DIR}/ to .git/info/exclude.")

    if not parts:
        return None
    return _session_context(" ".join(parts))


def handle_pre_agent(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    if caller is None:
        return None
    if caller["role"] == "driver":
        subagent_type = str(_tool_input(data).get("subagent_type") or "")
        if subagent_type in _DRIVER_SUBAGENTS:
            return None
        return _deny(
            "the Driver's Agent tool is for cartographer's map-driver and map-reviewer "
            f"subagents only, not {subagent_type!r}"
        )
    return _deny(
        "roles start children with agent_spawn: write the brief with brief_create, "
        "then call agent_spawn(child_name)"
    )


def _records_refusal(rel: str | None) -> str | None:
    if rel is not None and (rel == _RECORDS_DIR or rel.startswith(f"{_RECORDS_DIR}/")):
        return "the records folder is written by the ledger only"
    return None


def write_refusal(ledger: Ledger, caller: dict, raw_path: str) -> str | None:
    rel = repo_relative(ledger, raw_path)
    records = _records_refusal(rel)
    if records is not None:
        return records
    if caller["role"] != "coder":
        return "only a Coder writes project files; file a change request with the owner"

    claim = _claim_row(ledger, caller)
    if rel is None:
        return f"{raw_path} is outside the repo root. {_scratch_hint(claim)}"
    owned = _owned_paths(ledger, caller)
    if rel in owned:
        return None
    owner = ledger.who_owns(rel)["owner"] or "nobody"
    mine = " and ".join(owned) or "nothing"
    return f"{rel} is owned by {owner}; you own {mine}. {_scratch_hint(claim)}"


def handle_pre_write(ledger: Ledger, data: dict) -> dict | None:
    if _active_run_row(ledger) is None:
        return None

    raw_path = _tool_path(data)
    rel = repo_relative(ledger, raw_path)

    records = _records_refusal(rel)
    if records is not None:
        return _deny(records)

    caller = _gated_caller(ledger, data)
    if caller is None:
        if _role_of(ledger, data) is None:
            return None
        return _deny(
            "this swarm session is not a live agent of the run, so it writes no file. Call "
            "ledger_info() to see whether the ledger knows it"
        )

    reason = write_refusal(ledger, caller, raw_path)
    if reason is not None:
        target = rel if rel is not None else raw_path
        denied = _deny_unless_overridden(ledger, caller, "write", target, reason)
        if denied is not None:
            return denied
    return _expand_draft(ledger, caller, _tool_input(data), rel)


def _expand_draft(ledger: Ledger, caller: dict, tool_input: dict, rel: str | None) -> dict | None:
    placeholder = _DRAFT_CONTENT.fullmatch(str(tool_input.get("content") or ""))
    if placeholder is None or caller["role"] != "coder":
        return None
    try:
        text = ledger.draft_text(caller["run_id"], caller["agent_id"], int(placeholder[1]), rel)
    except LedgerError as exc:
        return _deny(str(exc))
    # No permissionDecision: Claude Code's permission flow still decides the Write.
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": {**tool_input, "content": text},
        }
    }


def _scratch_hint(claim: sqlite3.Row | None) -> str:
    if claim is None:
        return "You write only the file and test file your Lead claimed for you."
    home = claim["test_path"] or claim["path"]
    return (
        f"Write no scratch file anywhere else, .claude/ included: put a scratch helper or "
        f"a throwaway check in your test file {home}, and run it with tests_run"
    )


def _allowed_templates(ledger: Ledger, role: str) -> list[str]:
    if role == "driver":
        return [t for _, t in ledger.settings.full_build_parts()]
    templates = (
        ledger.settings.test_command,
        *ledger.settings.test_command_by_path.values(),
        ledger.settings.build_command,
        *ledger.settings.build_command_by_path.values(),
        ledger.settings.lint_command,
        *ledger.settings.lint_command_by_path.values(),
    )
    return [t for t in templates if t]


def _test_templates(ledger: Ledger) -> list[str]:
    templates = (ledger.settings.test_command, *ledger.settings.test_command_by_path.values())
    return [t for t in templates if t]


def _targeted_lints(ledger: Ledger, role: str) -> list[str]:
    if role == "driver":
        return []
    templates = (ledger.settings.lint_command, *ledger.settings.lint_command_by_path.values())
    return [t for t in templates if t and "{target}" in t]


def _lint_own_file(ledger: Ledger, caller: dict, template: str, argv: list[str]) -> bool:
    try:
        wanted = shlex.split(template, posix=_POSIX)
    except ValueError:
        return False
    if len(wanted) != len(argv):
        return False
    owned = _owned_paths(ledger, caller)
    for want, got in zip(wanted, argv):
        head, mark, tail = want.partition("{target}")
        if not mark:
            if got != want:
                return False
            continue
        if not (got.startswith(head) and got.endswith(tail) and len(got) >= len(head + tail)):
            return False
        path = got[len(head) : len(got) - len(tail)].strip("\"'")
        if "{target}" in tail or repo_relative(ledger, path) not in owned:
            return False
    return True


def _host_command(ledger: Ledger, command: str, role: str) -> bool:
    if role not in _HOST_COMMAND_ROLES:
        return False
    wanted = " ".join(command.split())
    return any(" ".join(command_line(c).split()) == wanted for c in ledger.settings.commands)


def _git_rm_paths(argv: list[str]) -> list[str] | None:
    if argv[:2] != ["git", "rm"]:
        return None
    paths = [a for a in argv[2:] if a not in _GIT_RM_FLAGS]
    if not paths or any(p.startswith("-") for p in paths):
        return None
    return paths


def _command_allowed(ledger: Ledger, command: str, caller: dict) -> bool:
    role = caller["role"]
    if _host_command(ledger, command, role):
        return True
    if SHELL_OPERATORS.search(command):
        return False
    try:
        argv = shlex.split(command, posix=_POSIX)
    except ValueError:
        return False
    if not argv or role == "manager":
        return False
    lints = _targeted_lints(ledger, role)
    tests = _test_templates(ledger) if role == "coder" else []
    for template in _allowed_templates(ledger, role):
        if template in lints or template in tests:
            continue
        prefix = shlex.split(template.replace("{target}", ""), posix=_POSIX)
        if prefix and argv[: len(prefix)] == prefix:
            return True
    if any(_lint_own_file(ledger, caller, lint, argv) for lint in lints):
        return True
    # A test name may follow "::", and only as a plain word: a shell expands anything else
    # into more arguments.
    if "$" not in command:
        plain = [_TEST_NAME.sub("", a) for a in argv]
        if any("{target}" in t and _lint_own_file(ledger, caller, t, plain) for t in tests):
            return True
    if role != "coder":
        return False
    removed = _git_rm_paths(argv)
    if removed is not None:
        owned = _deletable_paths(ledger, caller)
        relative = [repo_relative(ledger, p) for p in removed]
        if all(p is not None and p in owned for p in relative):
            for p in relative:
                ledger.mark_stale(caller["agent_id"], str(p))
            return True
        return False
    if argv[:2] == ["git", "branch"]:
        if _BRANCH_COMMAND.fullmatch(command) is None or _shell_rewrites(command, "branch"):
            return False
        return _is_branch_listing(shlex.split(command)[2:])
    if argv[0] != "git" or len(argv) < 2 or argv[1] not in _READONLY_GIT:
        return False
    return _writes_no_file(command)


def _shell_rewrites(command: str, subcommand: str) -> bool:
    masked = _QUOTED_SPAN.sub(
        lambda m: '"' + re.sub(r"[*?\[{},\s\\]", "_", m[0][1:-1]) + '"', command
    )
    if _PWSH_REWRITTEN.search(masked):
        return True
    if re.search(r"[{}]", _REF_BRACES.sub("", masked)):
        return True
    # `status` and `ls-files` have no `--output`, so a glob can add no write to them.
    if subcommand in ("status", "ls-files"):
        return False
    # A glob can match a file named like an option, unless the options have ended, or literal
    # text that is not a dash, or a whole `--flag=`, comes first. PowerShell splits at commas.
    plain = re.sub(r"\\[*?\[]", "_", masked).replace('"', "").replace("\\", "")
    words = plain.split()
    for before, word in zip(words, words[1:]):
        if word == "--" and subcommand != "branch":
            if not before.startswith("-") or "=" in before or before in _NO_VALUE_FLAGS:
                return False
        for part in word.split(","):
            glob = re.search(r"[*?\[]", part)
            if glob is None:
                continue
            head = part[: glob.start()]
            if not head or (head.startswith("-") and "=" not in head):
                return True
    return False


def _writes_no_file(command: str) -> bool:
    if _GIT_COMMAND.fullmatch(command) is None:
        return False
    argv = shlex.split(command)
    if _shell_rewrites(command, argv[1]):
        return False
    # --output is the one option of these subcommands that writes a file. PowerShell can
    # split a flag at `.` or `:`.
    flags = (re.split(r"[=.:]", arg, maxsplit=1)[0] for arg in argv[2:])
    return not any(len(flag) > 2 and "--output".startswith(flag) for flag in flags)


def _is_branch_listing(args: list[str]) -> bool:
    listing = named = False
    rest = iter(args)
    for arg in rest:
        if arg == "--":
            named = next(rest, None) is not None or named
            break
        if not arg.startswith("-"):
            named = True
            continue
        flag, attached, _ = arg.partition("=")
        if _BRANCH_SHORT_FLAGS.fullmatch(arg):
            listing = listing or "l" in arg
            continue
        if flag in _BRANCH_VALUE_FLAGS:
            if not attached:
                value = next(rest, "")
                # --sort and --format leave list mode off, so a value that the shell expands
                # into several words, or drops, can create a branch. PowerShell may drop `--`.
                unstable = flag in ("--sort", "--format") and any(c in value for c in "*?[{@")
                if unstable or value == "--":
                    return False
        elif arg not in _BRANCH_FLAGS and not (attached and flag in _BRANCH_ATTACHED_FLAGS):
            return False
        listing = listing or flag in _BRANCH_LIST_MODE
    return listing or not named


def handle_pre_shell(ledger: Ledger, data: dict) -> dict | None:
    if _active_run_row(ledger) is None:
        return None
    caller = _gated_caller(ledger, data)
    if caller is None:
        if _role_of(ledger, data) is None:
            return None
        return _deny(
            "this swarm session is not a live agent of the run, so it runs no shell command. "
            "Call ledger_info() to see whether the ledger knows it"
        )

    command = str(_tool_input(data).get("command") or "")
    _deny_or_override = partial(_deny_unless_overridden, ledger, caller, "shell", command)

    if caller["role"] not in ("coder", "driver", "manager"):
        return _deny_or_override("this role has no shell; use the ledger tools")
    if _command_allowed(ledger, command, caller):
        return None

    allowed = (
        [] if caller["role"] == "manager" else list(_allowed_templates(ledger, caller["role"]))
    )
    if caller["role"] in _HOST_COMMAND_ROLES:
        allowed += [command_line(c) for c in ledger.settings.commands]
    if caller["role"] == "coder":
        allowed.append("tests only on your own files; run them with tests_run")
        allowed.append("git rm of your own claimed paths")
        allowed.append("read-only git (status, diff, log, show, ls-files) without --output")
        allowed.append("git branch as a listing only")
        allowed.append(
            "for git, single-quote every glob and any argument with a space, `$`, braces or "
            "parentheses (`@{...}` and `^{...}` need no quotes); start no argument with a quote "
            "unless the quote closes at its end; use no backslash before a space or quote, and "
            'no `"` inside quotes (write %x22 in a log format, %22 in a branch format)'
        )
    if not allowed:
        return _deny_or_override(
            "this role's shell runs only the named host commands in the settings' commands "
            "list, and none is set"
        )
    reason = f"command not allowed; allowed: {'; '.join(allowed)}"
    if caller["role"] == "coder" and _DELETE_COMMAND.match(command):
        mine = ", ".join(_deletable_paths(ledger, caller)) or "none"
        reason += (
            ". To delete a file, call the ledger tool file_delete(path) on a path you own "
            f"({mine}); the shell deletes only through git rm of those paths"
        )
    return _deny_or_override(reason)


def handle_pre_ask(ledger: Ledger, data: dict) -> dict | None:
    if _active_run_row(ledger) is None or _role_of(ledger, data) is None:
        return None
    session_id = str(data.get("session_id") or "")
    try:
        entry = sessions.find_session(sessions.list_sessions(), session_id)
    except LedgerError:
        entry = None
    if entry is None or entry.get("kind") != "background":
        return None
    return _deny(
        "this is a background session, so nobody sees AskUserQuestion and the run would wait "
        "on it. Ask with user_ask(question), which notifies the user, and keep every part of "
        "the run that does not need the answer moving"
    )


def _role_of(ledger: Ledger, data: dict) -> str | None:
    caller = _data_caller(ledger, data)
    if caller is not None:
        return caller["role"]
    agent_type = str(data.get("agent_type") or "")
    role = agent_type.removeprefix("swarm-")
    return role if agent_type.startswith("swarm-") and role in ROLES else None


def _is_watch_call(tool_input: dict) -> bool:
    return " ".join(str(tool_input.get("command") or "").split()) == WATCH_COMMAND


def handle_pre_monitor(ledger: Ledger, data: dict) -> dict | None:
    role = _role_of(ledger, data)
    if role is None:
        return None
    tool_input = _tool_input(data)
    if role == "oracle" and tool_input.get("ws") is None and _is_watch_call(tool_input):
        return None
    return _deny(
        "a swarm role runs no Monitor of its own. The one Monitor call allowed is the "
        f"Oracle's watchdog: {MONITOR_CALL}"
    )


def _chain_names(ledger: Ledger, caller: dict) -> set[str]:
    names = {
        row["session_name"]
        for row in ledger.message_peers(ledger.conn, caller_of(caller))
        if row["session_name"]
    }
    names |= {
        row["to_session_name"]
        for row in ledger.conn.execute(
            "SELECT to_session_name FROM wakeups WHERE from_agent_id = ? AND sent_at IS NULL",
            (caller["agent_id"],),
        )
    }
    return names


def _send_refusal(ledger: Ledger, caller: dict, to: str) -> str | None:
    names = {
        row["session_name"]
        for row in ledger.conn.execute(
            "SELECT DISTINCT session_name FROM agents WHERE run_id = ? "
            "AND session_name IS NOT NULL",
            (caller["run_id"],),
        )
    }
    if to not in names:
        return (
            "SendMessage may target only a session of this run; valid session names: "
            f"{sorted(names)}"
        )
    allowed = _chain_names(ledger, caller)
    if caller["role"] == "oracle":
        # The Oracle's Stop hook names any waiting agent of a stalled run to wake.
        allowed |= {
            row["session_name"]
            for row in ledger.conn.execute(
                "SELECT session_name FROM agents WHERE run_id = ? AND ended_at IS NULL "
                "AND state != 'working' AND session_name IS NOT NULL",
                (caller["run_id"],),
            )
        }
    if to in allowed:
        return None
    return (
        f"SendMessage from {caller['name']} goes to its parent, its children, its siblings, or "
        f"a session it owes a wake-up: {sorted(allowed)}. Reach anyone else through that chain"
    )


def _direction_route(ledger: Ledger, caller: dict, to: str) -> str:
    row = ledger.conn.execute(
        "SELECT agent_id FROM agents WHERE run_id = ? AND session_name = ? AND ended_at IS NULL "
        "ORDER BY started_at DESC LIMIT 1",
        (caller["run_id"], to),
    ).fetchone()
    chain = list(parent_chain(ledger.conn, None if row is None else row["agent_id"]))[1:]
    for index, above in enumerate(chain):
        if above["ended_at"] is None and above["parent_agent_id"] == caller["agent_id"]:
            post = f"To give it direction, message_post to {json.dumps(above['name'])}"
            gone = next((a["name"] for a in reversed(chain[:index]) if a["ended_at"]), None)
            if gone is None:
                return f"{post}, which passes it down"
            return (
                f"{post}: {json.dumps(gone)} has ended, so ask it to brief and spawn a "
                "replacement under that name, which takes over its children, and to pass the "
                "direction to the replacement"
            )
    ended = next((a["name"] for a in chain if a["role"] == "manager"), None)
    under = "its phase" if ended is None else f"the ended Manager's name {json.dumps(ended)}"
    return (
        "No live agent between you and it takes your direction: brief and spawn a Manager under "
        f"{under}, which takes over its children, and put the direction in that brief"
    )


def _wake_text_refusal(ledger: Ledger, caller: dict, to: str, message: str) -> str | None:
    if caller["role"] != "oracle" or to in _chain_names(ledger, caller):
        return None
    if wake.text_allowed(ledger.conn, caller["run_id"], to, message.strip()):
        return None
    calls = [wake.wake_call(to, t) for t in wake.latest_texts(ledger.conn, caller["run_id"], to)]
    written = f"Call {' or '.join(calls)}" if calls else "It has written none for it"
    return (
        f"{to} is not your child and you owe it no wake-up, so a SendMessage to it carries only "
        f"a message the ledger wrote for it. {written}. {_direction_route(ledger, caller, to)}"
    )


def _run_paused(ledger: Ledger) -> bool:
    run = _active_run_row(ledger)
    return run is not None and run["state"] == "paused"


def handle_pre_send_message(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    if caller is None or caller["run_id"] is None:
        return None
    if _run_paused(ledger):
        return _deny(
            "The run is paused. Send nothing and end your turn; the ledger delivers what you "
            "owe after the resume."
        )
    to = wake.bare_session_name(str(_tool_input(data).get("to") or ""))
    message = str(_tool_input(data).get("message") or "")
    reason = _send_refusal(ledger, caller, to) or _wake_text_refusal(ledger, caller, to, message)
    return _deny(reason) if reason is not None else None


def handle_send_target(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    to = wake.bare_session_name(str(data.get("to") or ""))
    if caller is None or caller["run_id"] is None or not to:
        return None
    if _send_refusal(ledger, caller, to) is not None:
        return None
    target = ledger.conn.execute(
        "SELECT agent_id, name FROM agents WHERE run_id = ? AND session_name = ? "
        "AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1",
        (caller["run_id"], to),
    ).fetchone()
    if target is None:
        return None
    return {"session_id": target["agent_id"], "name": target["name"]}


def handle_pre_skill(ledger: Ledger, data: dict) -> dict | None:
    caller = _gated_caller(ledger, data)
    if caller is None or caller["role"] != "driver":
        return None
    tool_input = _tool_input(data)
    skill = str(tool_input.get("skill") or tool_input.get("command") or "")
    reason = ledger.drive_skill(caller["agent_id"], skill)
    return _deny(reason) if reason is not None else None


def handle_pre_ledger(ledger: Ledger, data: dict) -> dict:
    tool_name = str(data.get("tool_name") or "")
    method = tool_name.rsplit("__", 1)[-1]
    caller_id = _caller_id(data)

    caller = _swarm_caller(ledger, caller_id)
    if method == "override_grant" and (caller is None or caller["role"] != "oracle"):
        return _deny("override_grant is for the Oracle only")
    if caller is not None and caller["state"] == "registered" and method not in PRE_BIND_TOOLS:
        return _deny(unbound_reason(caller["name"]))
    if (
        caller is None
        and method not in IDENTITY_FREE_TOOLS | {"run_start"}
        and str(data.get("agent_type") or "").startswith("swarm-")
        and ledger.resume_pending()
    ):
        return _deny(_RESUMING)

    tool_input = dict(_tool_input(data))
    if method == "brief_get" and caller_id:
        ledger.brief_read(caller_id, str(tool_input.get("child_name") or ""))
    if method in IDENTITY_FREE_TOOLS:
        tool_input.pop("agent_id", None)
    else:
        tool_input["agent_id"] = caller_id
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": tool_input,
        }
    }


def _idle_since(ledger: Ledger, agent_id: str, fired_at: datetime | None) -> bool:
    if fired_at is None:
        return False
    row = ledger.conn.execute(
        "SELECT MAX(at) AS at FROM agent_events WHERE agent_id = ? AND to_state = 'idle'",
        (agent_id,),
    ).fetchone()
    idle_at = parse_stamp(row["at"]) if row is not None else None
    return idle_at is not None and idle_at >= fired_at


def _record_activity(
    ledger: Ledger, caller: dict, data: dict, tool_name: str, fired_at: datetime | None = None
) -> None:
    ledger.agent_heartbeat(caller["agent_id"], tool_name)
    # An async post_activity can land after the Stop hook set the agent idle; the tool call it
    # reports then came before the stop and must not wake the agent.
    if caller["state"] == "idle" and not _idle_since(ledger, caller["agent_id"], fired_at):
        ledger.agent_active(caller["agent_id"], "post_tool_use")
    if data.get("transcript_path") and not caller["transcript_path"]:
        ledger.agent_transcript(caller["agent_id"], str(data["transcript_path"]))


def _count_started_task(
    ledger: Ledger, caller: dict, data: dict, tool_name: str, fired_at: datetime | None = None
) -> None:
    response = data.get("tool_response")
    if not isinstance(response, dict):
        return
    if tool_name in ("Bash", "PowerShell"):
        started = bool(response.get("backgroundTaskId"))
    else:
        started = tool_name == "Agent" and response.get("status") == "async_launched"
    if started:
        ledger.background_started(caller["agent_id"], stamp(fired_at) if fired_at else None)


def handle_post_any(ledger: Ledger, data: dict) -> None:
    caller_id = _caller_id(data)
    if data.get("tool_name") == "PushNotification":
        run_id = _oracle_run_id(ledger, caller_id)
        if run_id is not None:
            message = str(_tool_input(data).get("message") or "")
            notify.mark_sent(ledger.conn, run_id, message)
    if _active_run_row(ledger) is None:
        return
    caller = _swarm_caller(ledger, caller_id)
    if caller is None:
        return

    tool_name = str(data.get("tool_name") or "")
    _record_activity(ledger, caller, data, tool_name)
    _count_started_task(ledger, caller, data, tool_name)

    if tool_name == "Monitor" and caller["role"] == "oracle":
        tool_input = _tool_input(data)
        if _is_watch_call(tool_input):
            timeout_ms = tool_input.get("timeout_ms")
            ledger.watch_armed(timeout_ms if isinstance(timeout_ms, int) else None)

    if tool_name == "SendMessage":
        to = wake.bare_session_name(str(_tool_input(data).get("to") or ""))
        if to:
            ledger.wakeups_sent(caller["agent_id"], to)

    if tool_name in _WRITE_TOOLS and caller["role"] == "coder":
        rel = repo_relative(ledger, _tool_path(data))
        if rel is not None:
            ledger.mark_stale(caller["agent_id"], rel)
    return


def handle_post_activity(ledger: Ledger, data: dict) -> None:
    tool_name = str(data.get("tool_name") or "")
    if tool_name in SYNC_POST_TOOLS or _active_run_row(ledger) is None:
        return
    caller = _data_caller(ledger, data)
    if caller is None:
        return
    fired_at = parse_stamp(data.get(FIRED_AT_KEY))
    _record_activity(ledger, caller, data, tool_name, fired_at)
    _count_started_task(ledger, caller, data, tool_name, fired_at)
    if tool_name in _SEARCH_TOOLS:
        tool_input = _tool_input(data)
        raw_path = str(tool_input.get("path") or "")
        ledger.graph_gap(
            caller["agent_id"],
            tool_name,
            str(tool_input.get("pattern") or "") or None,
            (repo_relative(ledger, raw_path) or raw_path) if raw_path else None,
            _found_paths(ledger, data.get("tool_response")),
        )
    return


def _found_paths(ledger: Ledger, response: object) -> list[str]:
    if isinstance(response, dict):
        filenames = response.get("filenames")
        if isinstance(filenames, list):
            raw = [str(name) for name in filenames]
        else:
            content = response.get("content")
            raw = _content_paths(content) if isinstance(content, str) else []
    elif isinstance(response, str):
        raw = _content_paths(response)
    else:
        raw = []
    found: list[str] = []
    for name in raw:
        path = repo_relative(ledger, name) or name
        if path not in found:
            found.append(path)
        if len(found) == _GAP_PATHS:
            break
    return found


def _content_paths(text: str) -> list[str]:
    paths = []
    for line in text.splitlines():
        match = _CONTENT_LINE.match(line)
        paths.append(match.group(1) if match else line.strip())
    return [p for p in paths if p]


def _parse_porcelain(output: str) -> list[str]:
    # `status --porcelain -z`: NUL-separated records with unquoted paths. A rename or copy
    # record ("XY new") is followed by one more field, the old path.
    paths = []
    fields = iter(output.split("\0"))
    for field in fields:
        if len(field) < 4:
            continue
        paths.append(field[3:])
        if field[0] in "RC" or field[1] in "RC":
            next(fields, None)
    return paths


_VIOLATION_PREFIX = "changed files outside its claim: "


def _tool_path(data: dict) -> str:
    tool_input = _tool_input(data)
    return str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")


def handle_post_shell(ledger: Ledger, data: dict) -> None:
    if _active_run_row(ledger) is None:
        return
    caller = _data_caller(ledger, data)
    if caller is None or caller["role"] != "coder":
        return

    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=ledger.repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return

    changed = _parse_porcelain(result.stdout)
    if not changed:
        return

    owned = set(_owned_paths(ledger, caller))
    others = {
        p
        for row in ledger.conn.execute(
            "SELECT f.path, f.test_path FROM files f JOIN modules m ON m.module_id = f.module_id "
            "JOIN phases ph ON ph.phase_id = m.phase_id WHERE ph.run_id = ?",
            (caller["run_id"],),
        )
        for p in (row["path"], row["test_path"])
        if p
    }

    violations = [
        p
        for p in changed
        if p not in owned
        and p not in others
        and not p.startswith(f"{_RECORDS_DIR}/")
        and not p.startswith("knowledge/")
    ]
    # Each stray path is reported once per agent. Without a baseline, a file the Coder did not
    # write (the user's own edit, build output) would post a new violation after every shell
    # call. A report's paths are stored newline-separated.
    reported = {
        path
        for row in ledger.conn.execute(
            "SELECT reason FROM agent_events WHERE agent_id = ? AND to_state = 'violation'",
            (caller["agent_id"],),
        )
        for path in (row["reason"] or "").removeprefix(_VIOLATION_PREFIX).split("\n")
    }
    violations = [p for p in dict.fromkeys(violations) if p not in reported]
    if not violations:
        return

    reason = _VIOLATION_PREFIX + "\n".join(violations)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO agent_events (agent_id, from_state, to_state, reason) "
            "VALUES (?, ?, 'violation', ?)",
            (caller["agent_id"], caller["state"], reason),
        )

    parent = ledger.conn.execute(
        "SELECT name FROM agents WHERE agent_id = ?", (caller["parent_agent_id"],)
    ).fetchone()
    if parent is not None:
        ledger.message_post(
            caller["name"],
            caller["agent_id"],
            parent["name"],
            f"Violation: {_VIOLATION_PREFIX}{', '.join(violations)}",
            type="change",
        )
    return


def handle_compact_check(ledger: Ledger, data: dict) -> dict | None:
    run = _active_run_row(ledger)
    caller = _data_caller(ledger, data)
    tokens = data.get("context_tokens")
    if (
        run is None
        or run["state"] != "active"
        or caller is None
        or caller["run_id"] != run["run_id"]
        or caller["role"] not in _COMPACTING_ROLES
        or not isinstance(tokens, int)
        or not ledger.context_regrown(caller["agent_id"], tokens, _COMPACT_REGROWTH)
    ):
        return None
    threshold = ledger.settings.compact_tokens
    if not threshold or tokens < threshold:
        return None
    ledger.release_held()
    if not wake.waits_on_others(ledger.conn, run["run_id"], caller["agent_id"]):
        return None
    return {"instructions": _compact_instructions(caller)}


def _compact_instructions(caller: dict) -> str:
    return (
        f"This is {caller['name']}, the {caller['role']} of a sentinel-swarm run. Keep this "
        "name and role, the goals and constraints of the brief or PRD and any path to it, "
        "open decisions and what is still to be done, every record id (phase, module, file, "
        "handoff, review, issue, change request, departure, directive, and test run ids), and "
        "the agents being waited on. Leave out tool output, file contents, and code."
    )


def handle_pre_compact(ledger: Ledger, data: dict) -> None:
    if _active_run_row(ledger) is None:
        return
    caller = _data_caller(ledger, data)
    if caller is None:
        return
    ledger.agent_compacted(caller["agent_id"], planned=data.get("planned") is True)
    return


_USAGE_FIELDS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}


def _sum_tokens(transcript_path: str | None) -> dict | None:
    if not transcript_path:
        return None
    try:
        path = Path(transcript_path)
        if not path.is_file():
            return None
        totals = {**dict.fromkeys(_USAGE_FIELDS, 0), "tool_uses": 0}
        responses: dict[object, tuple[str | None, dict, bool]] = {}
        with path.open("r", encoding="utf-8") as handle:
            for number, line in enumerate(handle):
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                message = record.get("message") or {}
                usage = message.get("usage")
                if usage:
                    # One response is written as one line per content block, each repeating
                    # its usage, so only the last line of each response id counts.
                    key = message.get("id") or record.get("uuid") or number
                    responses[key] = (message.get("model"), usage, bool(record.get("isSidechain")))
                content = message.get("content")
                if isinstance(content, list):
                    totals["tool_uses"] += sum(
                        1
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "tool_use"
                    )
        cost: float | None = 0.0
        answered: str | None = None
        for model, usage, sidechain in responses.values():
            for name, key in _USAGE_FIELDS.items():
                totals[name] += usage.get(key) or 0
            if model and model != SYNTHETIC_MODEL and not sidechain:
                answered = model
            priced = pricing.response_cost(model, usage)
            if priced is None and not any(usage.get(key) for key in _USAGE_FIELDS.values()):
                continue
            cost = None if cost is None or priced is None else cost + priced
        return totals | {"cost_usd": cost, "actual_model": answered}
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return None


def _agent_stop(
    ledger: Ledger, agent_id: str, transcript_path: str | None, end_reason: str | None = None
) -> None:
    ledger.agent_stop(
        agent_id,
        transcript_path=transcript_path,
        tokens=_sum_tokens(transcript_path),
        end_reason=end_reason,
    )


def _block_coder_stop_once(ledger: Ledger, caller: dict, data: dict) -> dict | None:
    if caller["role"] != "coder" or data.get("stop_hook_active"):
        return None

    already_blocked = ledger.conn.execute(
        "SELECT 1 FROM agent_events WHERE agent_id = ? AND to_state = 'stop_blocked'",
        (caller["agent_id"],),
    ).fetchone()
    if already_blocked is not None:
        return None
    waiting = ledger.conn.execute(
        "SELECT 1 FROM file_waits WHERE agent_id = ? AND closed_at IS NULL",
        (caller["agent_id"],),
    ).fetchone()
    if waiting is not None or ledger.running_test_runs(caller["agent_id"]):
        return None

    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO agent_events (agent_id, from_state, to_state, reason) "
            "VALUES (?, ?, 'stop_blocked', 'stop')",
            (caller["agent_id"], caller["state"]),
        )
    lead = ledger.conn.execute(
        "SELECT name FROM agents WHERE agent_id = ?", (caller["parent_agent_id"],)
    ).fetchone()
    lead_name = json.dumps(lead["name"] if lead is not None else "<your Lead>")
    return _block(
        "Your file has no handoff on record. Call handoff_submit. If a blocker stops you, "
        f'call message_post(to_name={lead_name}, type="blocked", body=<the blocker>) and '
        "make the SendMessage call its next field names, then stop. If you wait on a file "
        "another Coder is still writing, call wait_for(path, reason) instead: the ledger wakes you "
        "when that file is approved."
    )


def _live_session_ids() -> set[str] | None:
    try:
        return {
            str(entry.get("sessionId"))
            for entry in sessions.list_sessions()
            if sessions.is_running(entry)
        }
    except LedgerError:
        return None


def _wake_hint(agent: dict, live_ids: set[str] | None, text: str = wake.WAKE_TEXT) -> str:

    delivery = wake.route_wakeup(
        {
            "to_agent_id": agent["agent_id"],
            "to_name": agent["name"],
            "to_session_name": agent["session_name"],
            "pointer": text,
        },
        live=None if live_ids is None else agent["agent_id"] in live_ids,
    )
    if delivery.send is None:
        return f"resume it with {delivery.resume}"
    if delivery.kind == "resume":
        return f"its session is not running; resume it with {delivery.resume}"
    return f"wake it with {delivery.next}"


def _hint(
    ledger: Ledger,
    run_id: int,
    agent: dict,
    live_ids: set[str] | None,
    what: str | None = None,
) -> str:
    text = wake.WAKE_TEXT if what is None else wake.ledger_text(what)
    if agent["session_name"]:
        with write_tx(ledger.conn) as conn:
            wake.allow_text(conn, run_id, agent["session_name"], text)
    return _wake_hint(agent, live_ids, text)


def _wake_lines(ledger: Ledger, run_id: int, live: list[dict]) -> list[str]:
    by_id = {a["agent_id"]: a for a in live}
    waiting = {a["agent_id"]: a for a in live if a["state"] != "working"}
    live_ids = _live_session_ids()
    lines: list[str] = []
    named: set[str] = set()

    for handoff in submitted_handoffs(ledger.conn, run_id):
        reviewer = waiting.get(handoff["reviewer_id"])
        if reviewer is None:
            continue
        lines.append(
            f"handoff {handoff['handoff_id']} for {handoff['path']} waits on "
            f"{reviewer['name']}, which is {reviewer['state']}; "
            f"{_hint(ledger, run_id, reviewer, live_ids, wake.review_waits(handoff))}"
        )
        named.add(reviewer["agent_id"])

    for agent in waiting.values():
        unread = unread_count(ledger.conn, run_id, agent["name"])
        if unread:
            what = wake.unread_waits(unread)
            lines.append(
                f"{agent['name']} has {unread} unread message(s); "
                f"{_hint(ledger, run_id, agent, live_ids, what)}"
            )
            named.add(agent["agent_id"])

    open_crs = ledger.conn.execute(
        "SELECT cr_id, path, to_agent_id FROM change_requests WHERE run_id = ? AND state = 'open'",
        (run_id,),
    ).fetchall()
    for cr in open_crs:
        recipient = waiting.get(cr["to_agent_id"])
        if recipient is None or logical_state(recipient) != "idle":
            continue
        what = (
            f"change request {cr['cr_id']} for {cr['path']} waits for you; read it with cr_list "
            "and answer it with cr_accept."
        )
        lines.append(
            f"change request {cr['cr_id']} for {cr['path']} waits on {recipient['name']}, "
            f"which is idle; {_hint(ledger, run_id, recipient, live_ids, what)}"
        )
        named.add(recipient["agent_id"])

    completed_crs = ledger.conn.execute(
        "SELECT cr_id, path, from_agent_id FROM change_requests WHERE run_id = ? "
        "AND state = 'completed'",
        (run_id,),
    ).fetchall()
    for cr in completed_crs:
        verifier = ledger.nearest_live_agent(ledger.conn, cr["from_agent_id"])
        if verifier is None:
            continue
        agent = waiting.get(verifier["agent_id"])
        if agent is None or logical_state(agent) != "idle":
            continue
        what = (
            f"change request {cr['cr_id']} for {cr['path']} is completed; check it with cr_list, "
            "then call cr_verify."
        )
        lines.append(
            f"change request {cr['cr_id']} for {cr['path']} is completed and waits on "
            f"{agent['name']} to verify it, which is idle; "
            f"{_hint(ledger, run_id, agent, live_ids, what)}"
        )
        named.add(agent["agent_id"])

    def ancestors(agent_id: str) -> set[str]:
        found: set[str] = set()
        parent_id = by_id[agent_id]["parent_agent_id"]
        while parent_id in by_id and parent_id not in found:
            found.add(parent_id)
            parent_id = by_id[parent_id]["parent_agent_id"]
        return found

    covered: set[str] = set()
    for agent_id in named:
        covered |= ancestors(agent_id)
    idle = [
        a for a in waiting.values() if logical_state(a) == "idle" and a["agent_id"] not in named
    ]
    for agent in sorted(idle, key=lambda a: len(ancestors(a["agent_id"])), reverse=True):
        if agent["agent_id"] in covered:
            continue
        what = None
        if agent["role"] in ("manager", "lead"):
            what = (
                "none of your children is working; call message_inbox and run_status, then "
                "continue your work."
            )
        lines.append(
            f"{agent['name']} is idle and none of its children is working; "
            f"{_hint(ledger, run_id, agent, live_ids, what)}"
        )
        covered |= ancestors(agent["agent_id"])
    return lines


def _push_reason(ledger: Ledger, run_id: int | None) -> str | None:

    owed = notify.owed(ledger.conn, run_id) if run_id is not None else []
    if not owed:
        return None
    return "\n".join(
        [
            "You owe the user a notification. Make each call below, then stop. A result that "
            "says the notification was not sent still counts; do not repeat the call:",
            *(f"- {notify.push_call(n['message'])}" for n in owed),
        ]
    )


def _block(*reasons: str | None) -> dict | None:
    lines = [reason for reason in reasons if reason]
    return {"decision": "block", "reason": "\n".join(lines)} if lines else None


def handle_stop(ledger: Ledger, data: dict) -> dict | None:
    run = _active_run_row(ledger)
    caller_id = _caller_id(data)
    if run is None:
        if data.get("stop_hook_active"):
            return None
        _refresh_finished_report(ledger, caller_id, data.get("transcript_path"))
        return _block(_push_reason(ledger, _oracle_run_id(ledger, caller_id)))

    caller = _swarm_caller(ledger, caller_id)
    if caller is None:
        return None
    tasks = data.get("background_tasks")
    if isinstance(tasks, list):
        # The only Monitor a role may run is the swarm's own listener.
        work = [t for t in tasks if not (isinstance(t, dict) and t.get("type") == "monitor")]
        ledger.background_counted(caller["agent_id"], len(work))
    if not data.get("stop_hook_active"):
        results = _self_wakeup_text(ledger, caller["agent_id"])
        if results:
            return _block(results)
    if caller["role"] != "oracle":
        blocked = _member_stop(ledger, caller, data)
        if blocked is None or run["state"] != "paused":
            return blocked
        # The turn ends now; the step it still owes wakes it after the resume.
        ledger.hold_stop(run["run_id"], caller["agent_id"], blocked["reason"])
        ledger.agent_idle(caller["agent_id"], "stop")
        return None
    if data.get("stop_hook_active"):
        return None

    oracle = latest_live_oracle(ledger.conn, run["run_id"])
    if oracle is None or oracle["agent_id"] != caller_id:
        return None

    transcript_path = data.get("transcript_path")
    if transcript_path:
        _agent_stop(ledger, oracle["agent_id"], transcript_path)

    push = _push_reason(ledger, run["run_id"])
    if run["state"] == "paused":
        return _block(push)

    blocked = _oracle_work_block(ledger, run, dict(oracle))
    return _block(
        push,
        blocked["reason"] if blocked is not None else None,
        _ARM_WATCHDOG if _watch_unarmed(run) else None,
    )


def _watch_unarmed(run: dict) -> bool:
    now = utcnow()
    heartbeat = parse_stamp(run.get("watch_heartbeat_at"))
    if heartbeat is None or now - heartbeat > _WATCH_STALE:
        return True
    expires = parse_stamp(run.get("watch_expires_at"))
    return expires is not None and expires - now <= _WATCH_RENEW


def _child_starting(live: list[dict]) -> bool:
    now = utcnow()
    recent = [
        a
        for a in live
        if a["state"] == "registered"
        and (started := parse_stamp(a.get("started_at"))) is not None
        and now - started <= REGISTER_GRACE
    ]
    if not recent:
        return False
    live_ids = _live_session_ids()
    return live_ids is None or any(a["agent_id"] in live_ids for a in recent)


def _oracle_work_block(ledger: Ledger, run: dict, oracle: dict) -> dict | None:
    needs_user = ledger.conn.execute(
        "SELECT 1 FROM directives WHERE run_id = ? AND state = 'open' AND outcome = 'needs_user'",
        (run["run_id"],),
    ).fetchone()
    if needs_user is not None or ledger.running_test_runs(oracle["agent_id"]):
        return None

    live = [
        dict(row)
        for row in ledger.conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL AND state != 'released' "
            "AND role IN ('manager', 'lead', 'coder') ORDER BY started_at",
            (run["run_id"],),
        )
    ]
    if any(a["state"] == "working" for a in live) or _child_starting(live):
        return None
    if ledger.conn.execute(
        "SELECT 1 FROM spawn_queue WHERE run_id = ? AND state = 'queued'", (run["run_id"],)
    ).fetchone():
        return None

    plan_unlocked = ledger.plan_unlocked(oracle["name"], oracle["agent_id"])
    awaiting_review = len(submitted_handoffs(ledger.conn, run["run_id"], unpaused_only=True))
    live_claims = ledger.conn.execute(
        "SELECT COUNT(*) AS n FROM files f "
        "JOIN modules m ON m.module_id = f.module_id "
        "JOIN phases p ON p.phase_id = m.phase_id "
        "WHERE p.run_id = ? AND f.released_at IS NULL AND p.paused_at IS NULL",
        (run["run_id"],),
    ).fetchone()["n"]
    pending_phase_reviews = ledger.conn.execute(
        "SELECT COUNT(*) AS n FROM phases p WHERE p.run_id = ? AND p.state = 'handed_up' "
        "AND p.paused_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.phase_id = p.phase_id "
        "AND r.kind = 'oracle' AND r.outcome = 'accepted' AND r.created_at >= p.handed_up_at)",
        (run["run_id"],),
    ).fetchone()["n"]

    reasons = []
    if plan_unlocked:
        reasons.append(f"{len(plan_unlocked)} unlocked phase(s)")
    if awaiting_review:
        reasons.append(f"{awaiting_review} handoff(s) awaiting review")
    if live_claims:
        reasons.append(f"{live_claims} live file claim(s)")
    if pending_phase_reviews:
        reasons.append(f"{pending_phase_reviews} handed-up phase(s) awaiting an Oracle review")
    if live:
        reasons.append(f"{len(live)} live agent(s), none working")
    if not reasons:
        return None

    lines = _wake_lines(ledger, run["run_id"], live)
    if lines:
        lines.insert(0, "No agent is working, so no child will wake you.")
    elif live:
        live_ids = _live_session_ids()
        listed = "; ".join(
            f"{a['name']} ({a['state']}): {_hint(ledger, run['run_id'], a, live_ids)}" for a in live
        )
        lines = [f"Live agents: {listed}. Wake the one with pending work, or call run_pause."]
    else:
        lines = ["Continue the plan, or call run_finish."]

    if any("SendMessage(" in line for line in lines):
        lines.append(wake.AMBIGUOUS_NAME_RULE)
    return _block(f"The run still has work: {', '.join(reasons)}.", *lines, _PAUSE_HINT)


def _owed_steps(ledger: Ledger, agent_id: str) -> list[str]:
    return [ledger.wake_step(w) for w in ledger.owed_wakeups(agent_id)]


def _member_stop(ledger: Ledger, caller: dict, data: dict) -> dict | None:
    _agent_stop(ledger, caller["agent_id"], data.get("transcript_path"))

    if not data.get("stop_hook_active"):
        steps = [f"- {step}" for step in _owed_steps(ledger, caller["agent_id"])]
        unread = unread_count(ledger.conn, caller["run_id"], caller["name"])
        if steps or unread:
            lines = []
            if steps:
                lines += ["You still owe a wake-up. Make each call below, then stop:", *steps]
                if any("SendMessage(" in step for step in steps):
                    lines.append(wake.AMBIGUOUS_NAME_RULE)
            if unread:
                lines.append(
                    f"You have {unread} unread message(s). Call message_inbox, act on them, "
                    "then stop."
                )
            return _block(*lines)

    if caller["role"] == "driver" and ledger.release_closed_driver(caller["agent_id"]):
        return None
    if caller["state"] != "working":
        return None
    blocked = _block_coder_stop_once(ledger, caller, data)
    if blocked is not None:
        return blocked
    ledger.agent_idle(caller["agent_id"], "stop")
    return None


def handle_session_end(ledger: Ledger, data: dict) -> None:
    session_id = data.get("session_id")
    if session_id:
        _agent_stop(ledger, session_id, data.get("transcript_path"), data.get("reason"))
        if _active_run_row(ledger) is None:
            _refresh_finished_report(ledger, session_id, None)
    return


def _refresh_finished_report(
    ledger: Ledger, caller_id: str | None, transcript_path: str | None
) -> None:
    run = ledger.conn.execute(
        "SELECT * FROM runs WHERE state IN ('finished', 'closed') ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    if run is None or not caller_id:
        return
    oracle = ledger.conn.execute(
        "SELECT agent_id FROM agents WHERE run_id = ? AND role = 'oracle' AND agent_id = ?",
        (run["run_id"], caller_id),
    ).fetchone()
    if oracle is None:
        return
    if transcript_path:
        _agent_stop(ledger, caller_id, transcript_path)
    ledger.write_report(run["run_id"])


def handle_owed(ledger: Ledger, data: dict) -> dict | None:

    caller = _data_caller(ledger, data)
    if caller is None:
        return None
    if _run_paused(ledger):
        return {"wakeups": []}

    def sendable() -> list[dict]:
        return [
            w
            for w in ledger.owed_wakeups(caller["agent_id"])
            if caller["run_id"] is None
            or _send_refusal(ledger, caller, w["to_session_name"]) is None
        ]

    owed = sendable()
    if owed:
        stopped = ledger.wake_stopped_targets(list(dict.fromkeys(w["to_agent_id"] for w in owed)))
        owed = [w for w in sendable() if w["to_agent_id"] not in stopped]
    targets: dict[str, dict] = {}
    for wakeup in owed:
        target = targets.get(wakeup["to_agent_id"])
        if target is None:
            row = ledger.conn.execute(
                "SELECT role FROM agents WHERE agent_id = ?", (wakeup["to_agent_id"],)
            ).fetchone()
            target = targets[wakeup["to_agent_id"]] = {
                "session_id": wakeup["to_agent_id"],
                "session_name": wakeup["to_session_name"],
                "name": wakeup["to_name"],
                "role": row["role"] if row is not None else None,
                "pointers": [],
                "wakeup_ids": [],
            }
        target["pointers"].append(wakeup["pointer"])
        target["wakeup_ids"].append(wakeup["wakeup_id"])
    wakeups = []
    for target in targets.values():
        text = " ".join(target.pop("pointers"))
        target["text"] = wake.timed(text, wake.signal_for(ledger.conn, target["session_id"]))
        wakeups.append(target)
    return {"wakeups": wakeups}


def _self_wakeup_text(ledger: Ledger, agent_id: str) -> str | None:
    owed = ledger.take_self_wakeups(agent_id)
    if not owed:
        return None
    text = " ".join(dict.fromkeys(w["pointer"] for w in owed))
    return wake.timed(text, wake.signal_for(ledger.conn, agent_id))


def handle_self_owed(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    if caller is None:
        return None
    return {
        "text": _self_wakeup_text(ledger, caller["agent_id"]),
        "running": ledger.running_test_runs(caller["agent_id"]),
        "poll": ledger.polls_self_wakeups(caller["agent_id"]),
    }


def handle_wake_sent(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    if caller is None:
        return None
    raw = data.get("wakeup_ids")
    ids = [i for i in raw if isinstance(i, int)] if isinstance(raw, list) else []
    return {"sent": ledger.wakeups_paid(caller["agent_id"], ids)}


def handle_inbox_take(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    if caller is None or caller["run_id"] is None:
        return None
    return ledger.inbox_take(caller_of(caller))


def _settle(ledger: Ledger, data: dict, *, read: bool) -> dict | None:
    caller = _data_caller(ledger, data)
    claim = data.get("claim")
    if caller is None or not isinstance(claim, str) or not claim:
        return None
    return {"settled": ledger.inbox_settle(caller_of(caller), claim, read=read)}


def handle_inbox_ack(ledger: Ledger, data: dict) -> dict | None:
    return _settle(ledger, data, read=True)


def handle_inbox_release(ledger: Ledger, data: dict) -> dict | None:
    return _settle(ledger, data, read=False)


def _request_id(data: dict) -> int | None:
    raw = data.get("request_id")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else None


def handle_permission_request(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    run = live_run(ledger.conn)
    tool = data.get("tool_name")
    hold = ledger.settings.permission_hold_seconds
    if caller is None or run is None or caller["run_id"] != run["run_id"]:
        return None
    if hold <= 0 or not isinstance(tool, str) or not tool:
        return None
    reason = data.get("reason")
    row = permission.open_request(
        ledger.conn,
        run_id=run["run_id"],
        agent_id=caller["agent_id"],
        tool=tool,
        tool_input=_tool_input(data),
        reason=reason if isinstance(reason, str) else None,
        hold_seconds=hold,
        now=utcnow(),
    )
    return {
        "request_id": row["request_id"],
        "hold_seconds": hold,
        "wait_seconds": permission.WAIT_S,
        "expires_at": row["expires_at"],
    }


def handle_permission_wait(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    request_id = _request_id(data)
    if caller is None or request_id is None:
        return None
    raw = data.get("wait_seconds")
    wait = permission.WAIT_S
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        wait = min(permission.WAIT_S, max(0.0, float(raw)))
    row = permission.wait_answer(ledger.conn, request_id, caller["agent_id"], wait)
    if row is None:
        return None
    return {"state": row["state"], "note": row["note"]}


def handle_permission_close(ledger: Ledger, data: dict) -> dict | None:
    caller = _data_caller(ledger, data)
    request_id = _request_id(data)
    state = data.get("state")
    if caller is None or request_id is None or state not in permission.CLOSES:
        return None
    closed = permission.close(ledger.conn, request_id, caller["agent_id"], str(state), utcnow())
    return {"closed": closed}
