from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from . import (
    __version__,
    agentfiles,
    lock,
    memory,
    notify,
    pauses,
    procs,
    rekey,
    repo,
    sessions,
    settle,
    testlog,
    wake,
)
from .agreements import AgreementsMixin
from .capacity import WAITING_FOR_MEMORY, CapacityMixin
from .clock import stamp as format_stamp
from .clock import utcnow
from .closing import ClosingMixin
from .db import (
    NOW,
    connect,
    dict_rows,
    ensure_git_exclude,
    in_clause,
    ledger_path,
    row_dict,
    write_tx,
)
from .drafts import DraftsMixin
from .drive import DriveMixin, findings_named
from .identity import (
    EFFORT_LEVELS,
    Caller,
    LedgerError,
    NoConversation,
    ResumeClaimed,
    ResumeDeferred,
    SpawnDeferred,
    child_roles_of,
    require_role,
    require_run,
    resolve,
)
from .issues import IssuesMixin
from .messages import MessagesMixin
from .oversight import OversightMixin
from .queries import LIVE_RUN_STATES, PARK_SET, UNPARK_SET, latest_live_oracle
from .repo import RepoMixin
from .report import ReportMixin
from .review import ReviewMixin, live_agents, run_summary
from .second_review import (
    AUTHOR_NOTE,
    HANDED_OFF,
    INSTRUCTIONS,
    active_review,
    requirements_of,
    reviewable_handoff,
)
from .settings import Settings, load_settings, normalize_path_commands
from .waits import WaitsMixin, open_file_waits

_RESUME_POINTER = "Re-read your brief and your inbox in the ledger."
# The sender's mod delivers a wake-up first; the recipient takes one only after this long.
RECIPIENT_TAKES_AFTER_S = 60
_DEFERRED_RESUME = "resume_deferred"
_PHASE_STATES = ("planned", "unlocked", "working", "handed_up", "approved")
# The only moves phase_update makes. Approved is final. unlocked -> planned is the Oracle's
# re-lock of a phase nobody has started. The ledger's own writers (a returned phase review, a
# change-request fix wave) reopen a handed-up phase directly and do not pass through here.
_PHASE_MOVES = {
    "planned": ("unlocked",),
    "unlocked": ("working", "planned"),
    "working": ("handed_up",),
    "handed_up": ("approved", "working"),
    "approved": (),
}
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# A build command that serves or watches reloads on edits, and the Driver must test the build
# it made at the start of an exploration. profile_set refuses any of these words.
SERVER_WORDS = frozenset({"--watch", "serve", "dev-server"})
PACKAGE_MANAGERS = frozenset({"npm", "yarn", "pnpm"})
SERVER_SCRIPTS = frozenset({"dev", "start"})
_TOKEN_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "cost_usd",
    "tool_uses",
)


def _slashed(path: str) -> str:
    return path.strip().replace("\\", "/")


_RECORD_DIRS = frozenset({".git", ".sentinel-swarm", ".claude"})
_USER_SOURCES = ("user_chat", "outside_session", "skill")


def _user_named(conn: sqlite3.Connection, run_id: int | None, model: str) -> bool:
    run = conn.execute("SELECT prd FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    texts = [run["prd"] or ""] if run is not None else []
    texts += [
        row["body"]
        for row in conn.execute(
            f"SELECT body FROM directives WHERE run_id = ? AND source IN "
            f"({', '.join('?' for _ in _USER_SOURCES)})",
            (run_id, *_USER_SOURCES),
        )
    ]
    word = re.compile(rf"(?<![A-Za-z0-9]){re.escape(model)}(?![A-Za-z0-9])", re.IGNORECASE)
    return any(word.search(text) for text in texts)


def repo_path(repo_root: Path, raw: str) -> str:
    path = _slashed(raw)
    root = repo_root.resolve()
    rel: PurePosixPath | None = None
    if (
        path
        and not path.startswith((":", "/"))
        and not re.match(r"^[A-Za-z]:", path)
        and ".." not in PurePosixPath(path).parts
    ):
        try:
            rel = PurePosixPath((root / path).resolve().relative_to(root).as_posix())
        except ValueError:
            rel = None
    # Windows matches names case-insensitively and drops trailing dots and spaces, so
    # ".GIT." names the same folder as ".git".
    segments = [part.rstrip(". ").casefold() for part in rel.parts] if rel is not None else []
    if (
        not segments
        or segments[0] in _RECORD_DIRS
        or ".git" in segments
        or any(not s for s in segments)
    ):
        raise LedgerError(
            f"{raw!r} is not a repo path: name a file by its path from the repo root, inside "
            "the repo and outside .git, .claude, and .sentinel-swarm"
        )
    return str(rel)


def repo_slug(repo_root: Path) -> str:
    return re.sub(r"[^a-z0-9]", "-", repo_root.resolve().name.lower())


def session_name_for(repo_root: Path, run_id: int, child_name: str, stamp: str = "") -> str:
    run = f"r{run_id}-{stamp}" if stamp else f"r{run_id}"
    return f"{repo_slug(repo_root)}-{run}-{child_name}"


def run_stamp(started_at: str) -> str:
    # A stale session, local or over Remote Control, keeps its name after it ends, and a
    # rebuilt host restarts at run 1. The run's start time keeps a new session's name unique.
    return started_at[5:7] + started_at[8:10] + started_at[11:13] + started_at[14:16]


def server_word(command: str) -> str | None:
    words = command.split()
    for index, word in enumerate(words):
        if word in SERVER_WORDS or word.startswith("--watch="):
            return word
        if Path(word).stem.lower() not in PACKAGE_MANAGERS:
            continue
        rest = words[index + 1 :]
        if rest[:1] in (["run"], ["run-script"]):
            rest = rest[1:]
        if rest[:1] and rest[0] in SERVER_SCRIPTS:
            return " ".join(words[index : len(words) - len(rest) + 1])
    return None


def require_coder_name(name: str, ordinal: int, module_name: str) -> None:
    prefix = f"coder-p{ordinal}-{module_name}-"
    if not (name.startswith(prefix) and SLUG_RE.fullmatch(name[len(prefix) :])):
        raise LedgerError(
            f"a Coder of module {module_name!r} must be named {prefix}<file slug>, such as "
            f"{prefix}login, not {name!r}"
        )


def require_slug(label: str, value: str) -> None:
    if not SLUG_RE.fullmatch(value):
        raise LedgerError(
            f"{label} {value!r} is not a slug: use lowercase letters and digits joined by "
            "single hyphens, such as 'auth' or 'user-store'"
        )


def _require_replaceable(
    conn: sqlite3.Connection, c: Caller, child_role: str, replaces: str
) -> None:
    row = conn.execute(
        "SELECT name, role, ended_at FROM agents WHERE agent_id = ? AND run_id = ?",
        (replaces, c.run_id),
    ).fetchone()
    if row is None:
        raise LedgerError(f"replaces names {replaces!r}, which is no agent of this run")
    if row["role"] != child_role:
        raise LedgerError(f"replaces names {row['name']!r}, a {row['role']}, not a {child_role}")
    if row["ended_at"] is None:
        raise LedgerError(f"replaces names {row['name']!r}, which is still live; release it first")


def _replaced_ids(conn: sqlite3.Connection, brief: sqlite3.Row, new_id: str) -> list[str]:
    ids = [
        row["agent_id"]
        for row in conn.execute(
            "SELECT agent_id FROM agents WHERE run_id = ? AND name = ? AND agent_id != ? "
            "AND ended_at IS NOT NULL ORDER BY started_at",
            (brief["run_id"], brief["child_name"], new_id),
        )
    ]
    replaces = brief["replaces_agent_id"]
    if replaces and replaces != new_id and replaces not in ids:
        ids.append(replaces)
    return ids


def _parent_ended(conn: sqlite3.Connection, target: sqlite3.Row) -> bool:
    parent = conn.execute(
        "SELECT ended_at FROM agents WHERE agent_id = ?", (target["parent_agent_id"],)
    ).fetchone()
    return parent is not None and parent["ended_at"] is not None


class Ledger(
    ClosingMixin,
    CapacityMixin,
    AgreementsMixin,
    ReviewMixin,
    ReportMixin,
    RepoMixin,
    OversightMixin,
    DriveMixin,
    DraftsMixin,
    MessagesMixin,
    IssuesMixin,
    WaitsMixin,
):
    def __init__(
        self,
        repo_root: Path,
        *,
        db_path: Path | None = None,
        server_pid: int | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.server_pid = server_pid if server_pid is not None else os.getpid()
        self.settings = settings if settings is not None else load_settings(repo_root)
        self.db_path = db_path if db_path is not None else ledger_path(repo_root)
        self.conn = connect(self.db_path)
        self._pending_stops: list[tuple[str, str | None, list[str]]] = []
        if (repo_root / ".git").exists():
            ensure_git_exclude(repo_root)

    def adopt_run_profile(self, run_id: int | None) -> None:
        # profile_set may have run in another worker process, so the run's snapshot, not this
        # process's settings, holds the current commands.
        row = self.conn.execute(
            "SELECT settings_json FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is not None:
            self.settings.adopt_profile(row["settings_json"])

    @contextmanager
    def _release_tx(self) -> Iterator[sqlite3.Connection]:
        self._pending_stops = []
        with write_tx(self.conn) as conn:
            yield conn
        self._stop_released_sessions()

    def _stop_released_sessions(self) -> None:
        pending, self._pending_stops = self._pending_stops, []
        for agent_id, bg_id, earlier in pending:
            table = procs.snapshot()
            root = self._session_process(agent_id, table)
            tree = procs.tool_tree(table, *root) if root is not None else []
            outcomes = []
            if bg_id:
                try:
                    sessions.stop(bg_id)
                    outcomes.append(f"session {bg_id} stopped")
                except Exception as exc:
                    outcomes.append(f"session {bg_id} was not stopped: {exc}")
            outcomes += sessions.stop_listed(earlier, keep_bg_id=bg_id)
            stopped = self._stop_tree(tree)
            if stopped:
                outcomes.append(f"{stopped} process(es) its tools left running stopped")
            outcome = "; ".join(outcomes)
            with write_tx(self.conn) as conn:
                self._record_released_processes(conn, agent_id, root, table, tree)
                self._log_event(conn, agent_id, "released", "released", outcome)

    def _session_process(
        self, agent_id: str, table: dict[int, procs.Proc]
    ) -> tuple[int, int | None] | None:
        row = self.conn.execute(
            "SELECT session_pid, session_pid_created FROM agents WHERE agent_id = ?", (agent_id,)
        ).fetchone()
        pid = memory.session_pids().get(agent_id)
        if pid is not None and pid in table:
            return pid, table[pid].created
        if row is None or row["session_pid"] is None:
            return None
        current = table.get(row["session_pid"])
        if current is not None and not procs.same_process(current, row["session_pid_created"]):
            return None
        return row["session_pid"], row["session_pid_created"]

    def _stop_tree(self, tree: list[procs.Proc]) -> int:
        if not tree:
            return 0
        table = procs.snapshot()
        protected = procs.ancestors(table, os.getpid()) | {self.server_pid}
        left = procs.survivors(table, [(p.pid, p.created) for p in tree], protected)
        return sum(1 for proc in left if procs.terminate(proc))

    def halt_sessions(self, run_id: int) -> tuple[list[str], list[str]]:
        """Stops every session of the run at once and parks each stopped member agent.

        Returns the outcomes to show and the failures. The Oracle goes last, so that a stop
        run from its session still reaches the others.
        """
        stopped: list[str] = []
        failed: list[str] = []
        seen: set[str] = set()
        # A second pass catches a session that a spawn or resume started during the first.
        for _ in range(2):
            listing = sessions.list_sessions(retry=True)
            table = procs.snapshot()
            own = procs.ancestors(table, os.getpid())
            agents = self.conn.execute(
                "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL "
                "ORDER BY role = 'oracle', started_at",
                (run_id,),
            ).fetchall()
            for agent in agents:
                ids = {agent["agent_id"], *rekey.prior_ids(agent["prior_session_ids"])}
                for entry in listing:
                    if entry.get("sessionId") not in ids and (
                        not agent["bg_id"] or entry.get("id") != agent["bg_id"]
                    ):
                        continue
                    key = str(entry.get("id") or entry.get("sessionId"))
                    if key in seen:
                        continue
                    root = self._session_process(agent["agent_id"], table)
                    if not sessions.stoppable(entry) or (root is not None and root[0] in own):
                        if sessions.is_running(entry) and not sessions.is_stopped(entry):
                            seen.add(key)
                            if agent["role"] != "oracle":
                                self.hold_stop(run_id, agent["agent_id"], pauses.USER_STOP_POINTER)
                            stopped.append(f"{agent['name']}: left running, stop it yourself")
                        continue
                    seen.add(key)
                    tree = procs.tool_tree(table, *root) if root is not None else []
                    try:
                        sessions.stop(str(entry["id"]))
                    except LedgerError as exc:
                        failed.append(f"{agent['name']}: session {entry['id']} not stopped: {exc}")
                        continue
                    killed = self._stop_tree(tree)
                    note = f", {killed} tool process(es) stopped" if killed else ""
                    stopped.append(f"{agent['name']}: session {entry['id']} stopped{note}")
                    self._park_stopped(agent)
        return stopped, failed

    def _park_stopped(self, agent: sqlite3.Row) -> None:
        with write_tx(self.conn) as conn:
            if agent["role"] == "oracle":
                self._log_event(conn, agent["agent_id"], None, "user_stopped", pauses.USER_STOPPED)
                return
            conn.execute(
                f"UPDATE agents SET parked_at = {NOW}, park_reason = ?, {PARK_SET} "
                "WHERE agent_id = ? AND ended_at IS NULL",
                (pauses.USER_STOPPED, agent["agent_id"]),
            )
            self._log_event(conn, agent["agent_id"], None, "parked", pauses.USER_STOPPED)

    def _record_released_processes(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        root: tuple[int, int | None] | None,
        table: dict[int, procs.Proc],
        tree: list[procs.Proc],
    ) -> None:
        rows: list[tuple[int, int | None, str | None, int]] = [
            (p.pid, p.created, p.name, 0) for p in tree
        ]
        if root is not None:
            current = table.get(root[0])
            rows.append((root[0], root[1], current.name if current is not None else None, 1))
        conn.executemany(
            "INSERT OR IGNORE INTO released_processes (agent_id, pid, created, name, is_session) "
            "VALUES (?, ?, ?, ?, ?)",
            [(agent_id, *row) for row in rows],
        )

    def pause_for_config(self, exc: sessions.ConfigParseError) -> LedgerError:
        if sessions.claude_json_problem() is None:
            return sessions.ConfigParseError(str(exc))
        reason = sessions.config_pause_reason(str(exc))
        paused = False
        with write_tx(self.conn) as conn:
            run = conn.execute("SELECT * FROM runs WHERE state = 'active'").fetchone()
            oracle = latest_live_oracle(conn, run["run_id"]) if run is not None else None
            if run is not None and oracle is not None:
                pauses.record_pause(
                    conn,
                    run["run_id"],
                    oracle["agent_id"],
                    reason,
                    pauses.CONFIG_CHECK,
                    self.settings.channels_for("run_paused"),
                    utcnow(),
                )
                paused = True
        label = pauses.CHECKS[pauses.CONFIG_CHECK].label
        note = f" The ledger paused the run; it resumes by itself once {label}." if paused else ""
        return sessions.ConfigParseError(f"{reason}.{note}")

    def _log_event(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        from_state: str | None,
        to_state: str,
        reason: str | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO agent_events (agent_id, from_state, to_state, reason) VALUES (?, ?, ?, ?)",
            (agent_id, from_state, to_state, reason),
        )

    def _agent_dict(self, agent_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        return dict(row) if row is not None else {}

    def _active_run(self, conn: sqlite3.Connection) -> sqlite3.Row:
        row = conn.execute(f"SELECT * FROM runs WHERE {LIVE_RUN_STATES}").fetchone()
        if row is None:
            raise LedgerError("no active run")
        return row

    def pause_reason(self, run_id: int) -> str | None:
        row = self.conn.execute(
            "SELECT e.reason FROM agent_events e JOIN agents a ON a.agent_id = e.agent_id "
            "WHERE a.run_id = ? AND e.to_state = 'paused' ORDER BY e.event_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return row["reason"] if row is not None else None

    def run_start(self, prd: str, session_id: str, oracle_name: str = "oracle") -> dict:
        listing: list[dict] | None = None
        listing_error: LedgerError | None = None
        try:
            listing = sessions.list_sessions()
        except LedgerError as exc:
            listing_error = exc
        own = sessions.find_session(listing or [], session_id)
        session_name = str(own["name"]) if own is not None and own.get("name") else None

        resumed: dict | None = None
        replaced: tuple[str, list[str]] | None = None
        run_id: int | None = None
        try:
            with write_tx(self.conn) as conn:
                active = conn.execute(f"SELECT * FROM runs WHERE {LIVE_RUN_STATES}").fetchone()
                if active is not None:
                    self._refuse_live_oracle(conn, active, session_id, listing, listing_error)
                    resumed, replaced = self._run_resume(conn, active, session_id, session_name)
                else:
                    run_id = self._open_run(conn, prd, session_id, oracle_name, session_name)
        except BaseException:
            if resumed is None:
                # The rollback undid the run, but the lock file is outside the transaction.
                lock.release_owned(self.repo_root, self.server_pid)
            raise

        if replaced is not None and listing is not None:
            self._stop_replaced_oracle(*replaced, listing)
        others = lock.live_swarms(self.server_pid)
        if resumed is not None:
            return resumed | {"oracle": self._agent_dict(session_id), "other_swarms": others}
        return {
            "run": row_dict(self.conn, "runs", "run_id", run_id),
            "oracle": self._agent_dict(session_id),
            "resumed": False,
            "other_swarms": others,
        }

    def _open_run(
        self,
        conn: sqlite3.Connection,
        prd: str,
        session_id: str,
        oracle_name: str,
        session_name: str | None,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO runs (prd, state, plugin_version, settings_json) "
            "VALUES (?, 'active', ?, ?)",
            (prd, __version__, self.settings.snapshot()),
        )
        run_id = cur.lastrowid
        assert run_id is not None
        lock.acquire(self.repo_root, run_id, self.server_pid)

        conn.execute(
            "INSERT INTO agents (agent_id, name, role, runtime, model, effort, run_id, state, "
            f"session_name, started_at) VALUES (?, ?, 'oracle', ?, ?, ?, ?, 'working', ?, {NOW})",
            (
                session_id,
                oracle_name,
                self.settings.runtime.get("oracle"),
                agentfiles.oracle_model(self.repo_root, self.settings.models.get("oracle", [])),
                self.settings.effort.get("oracle"),
                run_id,
                session_name,
            ),
        )
        self._log_event(conn, session_id, None, "working", "run_start")
        return run_id

    def _refuse_live_oracle(
        self,
        conn: sqlite3.Connection,
        run: sqlite3.Row,
        session_id: str,
        listing: list[dict] | None,
        listing_error: LedgerError | None,
    ) -> None:
        holder = conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND role = 'oracle' AND ended_at IS NULL "
            "AND agent_id != ? ORDER BY started_at DESC LIMIT 1",
            (run["run_id"], session_id),
        ).fetchone()
        if holder is None:
            return
        if listing is None:
            raise LedgerError(
                f"cannot tell whether run {run['run_id']}'s Oracle session is still running, "
                f"so run_start refuses: {listing_error}"
            )
        entry = sessions.find_session(listing, holder["agent_id"])
        if entry is not None and sessions.is_running(entry):
            label = holder["session_name"] or entry.get("name") or holder["agent_id"]
            raise LedgerError(
                f"run {run['run_id']} is held by the Oracle session {label!r}, which is still "
                "running. One swarm runs per repo: finish or stop that session first"
            )

    def _run_resume(
        self,
        conn: sqlite3.Connection,
        run: sqlite3.Row,
        session_id: str,
        session_name: str | None,
    ) -> tuple[dict, tuple[str, list[str]] | None]:
        oracle = conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND role = 'oracle' "
            "ORDER BY started_at DESC LIMIT 1",
            (run["run_id"],),
        ).fetchone()
        if oracle is None:
            raise LedgerError("the active run has no Oracle row")
        old_id = oracle["agent_id"]
        replaced = None
        if old_id == session_id:
            if session_name is not None:
                conn.execute(
                    "UPDATE agents SET session_name = ? WHERE agent_id = ?",
                    (session_name, session_id),
                )
        else:
            conn.execute(
                f"UPDATE agents SET ended_at = COALESCE(ended_at, {NOW}), "
                "end_reason = COALESCE(end_reason, 'resumed by a new session'), "
                "state = 'released' WHERE agent_id = ?",
                (old_id,),
            )
            conn.execute(
                "INSERT INTO agents (agent_id, name, role, runtime, model, effort, "
                "settings_json, run_id, state, session_name, started_at) "
                f"VALUES (?, ?, 'oracle', ?, ?, ?, ?, ?, 'working', ?, {NOW})",
                (
                    session_id,
                    oracle["name"],
                    oracle["runtime"],
                    agentfiles.oracle_model(self.repo_root, self.settings.models.get("oracle", [])),
                    oracle["effort"] or self.settings.effort.get("oracle"),
                    oracle["settings_json"],
                    run["run_id"],
                    session_name,
                ),
            )
            self._repoint_children(conn, old_id, session_id)
            self._log_event(conn, session_id, oracle["state"], "working", f"resumed from {old_id}")
            replaced = (old_id, [old_id, *rekey.prior_ids(oracle["prior_session_ids"])])
        if run["state"] == "paused":
            conn.execute(
                "UPDATE runs SET state = 'active', pause_check = NULL, paused_at = NULL "
                "WHERE run_id = ?",
                (run["run_id"],),
            )
            self._log_event(conn, session_id, "paused", "active", "resumed from pause")
        pauses.owe_stopped_wakeups(conn, run["run_id"], session_id, utcnow())
        resumed = {
            "run": row_dict(conn, "runs", "run_id", run["run_id"]),
            "oracle": self._agent_dict(session_id),
            "resumed": True,
        }
        return resumed, replaced

    def _stop_replaced_oracle(
        self, old_id: str, session_ids: list[str], listing: list[dict]
    ) -> None:
        stopped = sessions.stop_listed(session_ids, listing=listing)
        if stopped:
            with write_tx(self.conn) as conn:
                self._log_event(
                    conn, old_id, "released", "earlier_session_stopped", "; ".join(stopped)
                )

    def _repoint_children(self, conn: sqlite3.Connection, old_id: str, new_id: str) -> None:
        children = conn.execute(
            "SELECT agent_id, state FROM agents WHERE parent_agent_id = ? AND ended_at IS NULL",
            (old_id,),
        ).fetchall()
        conn.execute(
            "UPDATE agents SET parent_agent_id = ? WHERE parent_agent_id = ? AND ended_at IS NULL",
            (new_id, old_id),
        )
        conn.execute(
            "UPDATE briefs SET parent_agent_id = ? WHERE parent_agent_id = ?", (new_id, old_id)
        )
        for child in children:
            self._log_event(
                conn,
                child["agent_id"],
                child["state"],
                child["state"],
                f"parent {old_id} replaced by {new_id}",
            )

    def run_pause(
        self,
        caller: str,
        agent_id: str,
        reason: str,
        phases: list[int] | None = None,
        clear_check: str | None = None,
    ) -> dict:
        if not reason.strip():
            raise LedgerError("run_pause needs a reason the user can act on")
        if clear_check is not None and clear_check not in pauses.CHECKS:
            raise LedgerError(
                f"unknown clear_check {clear_check!r}; use one of {sorted(pauses.CHECKS)}"
            )
        if phases is not None and not phases:
            raise LedgerError(
                "phases names no phase; list the phases to pause, or leave phases out to "
                "pause the whole run"
            )
        if phases:
            return self._pause_phases(caller, agent_id, reason, phases)
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            run = self._active_run(conn)
            if run["state"] == "paused":
                raise LedgerError("the run is already paused; run_start resumes it")
            pauses.record_pause(
                conn,
                run["run_id"],
                c.agent_id,
                reason,
                clear_check,
                self.settings.channels_for("run_paused"),
                utcnow(),
            )

        return row_dict(self.conn, "runs", "run_id", run["run_id"]) | {"reason": reason}

    @staticmethod
    def _require_run_phases(
        conn: sqlite3.Connection, run_id: int | None, phase_ids: list[int]
    ) -> None:
        found = {
            row["phase_id"]
            for row in conn.execute(
                f"SELECT phase_id FROM phases WHERE run_id = ? AND phase_id IN "
                f"({in_clause(phase_ids)})",
                (run_id, *phase_ids),
            )
        }
        missing = [pid for pid in phase_ids if pid not in found]
        if missing:
            raise LedgerError(f"unknown phase_id(s) for this run: {missing}")

    def _phases_by_id(self, phase_ids: list[int]) -> list[dict]:
        return dict_rows(
            self.conn.execute(
                f"SELECT * FROM phases WHERE phase_id IN ({in_clause(phase_ids)}) ORDER BY ordinal",
                phase_ids,
            )
        )

    def _pause_phases(self, caller: str, agent_id: str, reason: str, phase_ids: list[int]) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            run = self._active_run(conn)
            self._require_run_phases(conn, run["run_id"], phase_ids)
            conn.execute(
                f"UPDATE phases SET paused_at = {NOW}, pause_reason = ? WHERE phase_id IN "
                f"({in_clause(phase_ids)})",
                (reason, *phase_ids),
            )

        paused = self._phases_by_id(phase_ids)
        return row_dict(self.conn, "runs", "run_id", run["run_id"]) | {
            "reason": reason,
            "paused_phases": paused,
        }

    def phase_resume(self, caller: str, agent_id: str, phase_ids: list[int]) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            self._require_run_phases(conn, c.run_id, phase_ids)
            conn.execute(
                "UPDATE phases SET paused_at = NULL, pause_reason = NULL WHERE phase_id IN "
                f"({in_clause(phase_ids)})",
                phase_ids,
            )

        return {"resumed_phases": self._phases_by_id(phase_ids)}

    def run_status(self, caller: str, agent_id: str, include_prd: bool = False) -> dict:
        conn = self.conn
        c = resolve(conn, caller, agent_id)
        run = self._active_run(conn)
        run_id = run["run_id"]

        phases = dict_rows(
            conn.execute("SELECT * FROM phases WHERE run_id = ? ORDER BY ordinal", (run_id,))
        )
        modules = dict_rows(
            conn.execute(
                "SELECT modules.* FROM modules "
                "JOIN phases ON phases.phase_id = modules.phase_id "
                "WHERE phases.run_id = ? ORDER BY modules.module_id",
                (run_id,),
            )
        )
        files = dict_rows(
            conn.execute(
                "SELECT files.* FROM files "
                "JOIN modules ON modules.module_id = files.module_id "
                "JOIN phases ON phases.phase_id = modules.phase_id "
                "WHERE phases.run_id = ? ORDER BY files.file_id",
                (run_id,),
            )
        )
        for file_row in files:
            # files.owner_agent_id holds the owner's agent name, not an agent id.
            file_row["owner"] = file_row.pop("owner_agent_id")
        issues = dict_rows(
            conn.execute(
                "SELECT * FROM issues WHERE run_id = ? AND state = 'open' ORDER BY issue_id",
                (run_id,),
            )
        )
        if c.role == "lead":
            issues = [row for row in issues if not self._hidden_from_lead(c, row)]
        directives = dict_rows(
            conn.execute(
                "SELECT * FROM directives WHERE run_id = ? AND state = 'open' "
                "ORDER BY directive_id",
                (run_id,),
            )
        )

        return {
            "run": run_summary(run, include_prd),
            "phases": phases,
            "modules": modules,
            "files": files,
            "agents": live_agents(conn, run_id),
            "issues": issues,
            "directives": directives,
            "file_waits": open_file_waits(conn, run_id),
            "capacity": self.capacity(run_id),
        }

    def run_finish(self, caller: str, agent_id: str, outcome: str) -> dict:
        with self._release_tx() as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            run = self._active_run(conn)
            run_id = run["run_id"]
            self._require_run_settled(conn, run_id)
            self._block_run_finish_for_cr(conn, run_id)
            self._block_run_finish_for_departures(conn, run_id)
            self._block_run_finish_for_driver(run_id)

            conn.execute(
                f"UPDATE runs SET state = 'finished', outcome = ?, ended_at = {NOW} "
                "WHERE run_id = ?",
                (outcome, run_id),
            )
            for row in conn.execute(
                "SELECT agent_id FROM agents WHERE run_id = ? AND role != 'oracle' "
                "AND ended_at IS NULL",
                (run_id,),
            ).fetchall():
                self._release_agent(conn, row["agent_id"], "run_finish")
            notify.record(
                conn,
                run_id,
                kind="done",
                event_key=f"run_finished:{run_id}",
                message=f"The swarm run finished: {outcome}",
                channels=self.settings.channels_for("run_finished"),
            )

        # The run is no longer live, so its lock goes now: a report that fails to write must
        # not leave the repo locked against the next run_start.
        lock.release(self.repo_root, run_id)
        testlog.delete_run_logs(self.conn, self.db_path, run_id)

        report = self.report_build(caller, agent_id)
        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE agents SET state = 'released', ended_at = {NOW}, "
                "end_reason = 'run_finish' WHERE agent_id = ?",
                (c.agent_id,),
            )
            self._log_event(conn, c.agent_id, "working", "released", "run_finish")

        run_row = row_dict(self.conn, "runs", "run_id", run_id)
        run_row["report_path"] = report["path"]
        return run_row

    @staticmethod
    def _require_run_settled(conn: sqlite3.Connection, run_id: int) -> None:
        unapproved = conn.execute(
            "SELECT COUNT(*) AS n FROM phases WHERE run_id = ? AND state != 'approved'",
            (run_id,),
        ).fetchone()["n"]
        if unapproved:
            raise LedgerError(f"{unapproved} phase(s) are not approved")

        live_claims = conn.execute(
            "SELECT COUNT(*) AS n FROM files "
            "JOIN modules ON modules.module_id = files.module_id "
            "JOIN phases ON phases.phase_id = modules.phase_id "
            "WHERE phases.run_id = ? AND files.released_at IS NULL",
            (run_id,),
        ).fetchone()["n"]
        if live_claims:
            raise LedgerError(f"{live_claims} file claim(s) are still live")

        open_directives = conn.execute(
            "SELECT COUNT(*) AS n FROM directives WHERE run_id = ? AND state = 'open'",
            (run_id,),
        ).fetchone()["n"]
        if open_directives:
            raise LedgerError(f"{open_directives} directive(s) are still open")

        open_deferrals = conn.execute(
            "SELECT COUNT(*) AS n FROM deferrals WHERE run_id = ? AND state = 'open'",
            (run_id,),
        ).fetchone()["n"]
        if open_deferrals:
            raise LedgerError(f"{open_deferrals} deferral(s) are still open")

    def profile_set(
        self,
        caller: str,
        agent_id: str,
        test_command: str | None = None,
        build_command: str | None = None,
        lint_command: str | None = None,
        test_command_by_path: dict[str, str] | None = None,
        lint_command_by_path: dict[str, str] | None = None,
        build_command_by_path: dict[str, str] | None = None,
    ) -> dict:
        path_commands: dict[str, dict[str, str]] = {}
        for key, given in (
            ("test_command_by_path", test_command_by_path),
            ("lint_command_by_path", lint_command_by_path),
            ("build_command_by_path", build_command_by_path),
        ):
            if given is None:
                continue
            path_commands[key] = normalize_path_commands(given)
            if len(path_commands[key]) != len(given):
                raise LedgerError(
                    f"{key} needs, for each entry, a repo-relative folder with no "
                    "'..' and no repeat once normalized, and a non-empty command"
                )
        for prefix, command in (build_command_by_path or {}).items():
            word = server_word(command)
            if word is not None:
                raise LedgerError(
                    f"build_command_by_path entry {prefix!r} ({command!r}) starts a server or a "
                    f"watcher ({word!r}). Name the one-shot build, such as 'npm run build'"
                )
        word = server_word(build_command) if build_command is not None else None
        if word is not None:
            raise LedgerError(
                f"build_command {build_command!r} starts a server or a watcher ({word!r}). The "
                "Driver tests one build made at the start of an exploration, never a server "
                "that reloads on edits: name the one-shot build, such as 'npm run build'"
            )
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            run_id = require_run(c, "oracle")

            self.adopt_run_profile(run_id)
            if test_command is not None:
                self.settings.test_command = test_command
            if build_command is not None:
                self.settings.build_command = build_command
            if lint_command is not None:
                self.settings.lint_command = lint_command
            for key, commands in path_commands.items():
                setattr(self.settings, key, commands)

            conn.execute(
                "UPDATE runs SET settings_json = ? WHERE run_id = ?",
                (self.settings.snapshot(), run_id),
            )

        return {
            "test_command": self.settings.test_command,
            "build_command": self.settings.build_command,
            "lint_command": self.settings.lint_command,
            "test_command_by_path": self.settings.test_command_by_path,
            "lint_command_by_path": self.settings.lint_command_by_path,
            "build_command_by_path": self.settings.build_command_by_path,
        }

    def guidelines_set(self, caller: str, agent_id: str, body: str) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            cur = conn.execute(
                "INSERT INTO guidelines (run_id, body) VALUES (?, ?)", (c.run_id, body)
            )
            guideline_id = cur.lastrowid

        return row_dict(self.conn, "guidelines", "guideline_id", guideline_id)

    def guidelines_get(self, caller: str, agent_id: str) -> dict:
        c = resolve(self.conn, caller, agent_id)
        row = self.conn.execute(
            "SELECT * FROM guidelines WHERE run_id = ? ORDER BY guideline_id DESC LIMIT 1",
            (c.run_id,),
        ).fetchone()
        return dict(row) if row is not None else {}

    def phase_add(
        self,
        caller: str,
        agent_id: str,
        name: str,
        depends_on: list[int] | None = None,
        goal: str | None = None,
    ) -> dict:
        goal = (goal or "").strip() or None
        depends_on = depends_on or []
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            depends_on = list(dict.fromkeys(depends_on))
            if depends_on:
                self._require_run_phases(conn, c.run_id, depends_on)
            ordinal = conn.execute(
                "SELECT COALESCE(MAX(ordinal), 0) + 1 AS n FROM phases WHERE run_id = ?",
                (c.run_id,),
            ).fetchone()["n"]
            if not name.startswith(f"p{ordinal}-"):
                name = f"p{ordinal}-{name}"
            require_slug("phase name", name)
            cur = conn.execute(
                "INSERT INTO phases (run_id, name, ordinal, state) VALUES (?, ?, ?, 'planned')",
                (c.run_id, name, ordinal),
            )
            phase_id = cur.lastrowid
            for dep_id in depends_on:
                conn.execute(
                    "INSERT INTO phase_deps (phase_id, depends_on_phase_id) VALUES (?, ?)",
                    (phase_id, dep_id),
                )
            if goal is not None:
                conn.execute(
                    "INSERT INTO phase_goals (phase_id, goal) VALUES (?, ?)", (phase_id, goal)
                )

        phase = row_dict(self.conn, "phases", "phase_id", phase_id)
        phase["depends_on"] = list(depends_on)
        phase["goal"] = goal
        return phase

    def phase_update(self, caller: str, agent_id: str, phase_id: int, state: str) -> dict:
        if state not in _PHASE_STATES:
            raise LedgerError(f"unknown phase state {state!r}")
        wakeup = None
        with self._release_tx() as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle", "manager")
            if c.role == "manager" and (
                c.phase_id != phase_id or state not in ("working", "handed_up")
            ):
                raise LedgerError("a Manager sets only its own phase to working or handed_up")
            phase_row = conn.execute(
                "SELECT state, run_id FROM phases WHERE phase_id = ?", (phase_id,)
            ).fetchone()
            if phase_row is None or phase_row["run_id"] != c.run_id:
                raise LedgerError(f"unknown phase_id {phase_id!r} in this run")
            current = phase_row["state"]
            legal = _PHASE_MOVES.get(current, ())
            if state not in legal:
                raise LedgerError(
                    f"phase {phase_id} is {current}, so phase_update cannot set it to {state}. "
                    f"Legal next states: {', '.join(legal) if legal else 'none (final)'}"
                )
            if current == "unlocked" and state == "planned":
                if c.role != "oracle":
                    raise LedgerError("only the Oracle re-locks a phase")
                self._require_phase_unstarted(conn, phase_id)

            if state == "approved":
                self._approve_phase(conn, phase_id)
            elif state == "handed_up":
                self._block_phase_hand_up_for_cr(conn, phase_id)
                self._require_leads_released(conn, phase_id)
                conn.execute(
                    f"UPDATE phases SET state = ?, handed_up_at = {NOW} WHERE phase_id = ?",
                    (state, phase_id),
                )
            else:
                if state == "unlocked":
                    self._require_deps_approved(conn, phase_id)
                conn.execute("UPDATE phases SET state = ? WHERE phase_id = ?", (state, phase_id))

            if state == "handed_up" and c.parent_agent_id is not None:
                phase_name = conn.execute(
                    "SELECT name FROM phases WHERE phase_id = ?", (phase_id,)
                ).fetchone()["name"]
                wakeup = self._owe_wakeup(
                    conn,
                    c,
                    c.parent_agent_id,
                    "phase_update",
                    f"Phase {phase_id} ({phase_name}) is handed up and waiting in the ledger.",
                )

        phase = row_dict(self.conn, "phases", "phase_id", phase_id)
        if state == "handed_up":
            phase["next"] = self.next_step(wakeup)
        if state == "approved":
            phase["commit"] = self._commit_phase(c.agent_id, phase)
            self._notify_phase_approved(phase)
        return phase

    def _notify_phase_approved(self, phase: dict) -> None:
        commit = phase["commit"]
        message = f"Phase {phase['phase_id']} ({phase['name']}) approved"
        kind = "done"
        if commit["committed"]:
            message += f", committed as {commit['sha']}"
        elif self.settings.commit_phases:
            message += f", not committed: {commit['reason']}"
            kind = "warning"
        with write_tx(self.conn) as conn:
            notify.record(
                conn,
                phase["run_id"],
                kind=kind,
                event_key=f"phase_approved:{phase['phase_id']}",
                message=message,
                channels=self.settings.channels_for("phase_approved"),
            )

    def _commit_phase(self, agent_id: str, phase: dict) -> dict:
        if not self.settings.commit_phases:
            return {"committed": False, "reason": "commit_phases is off"}
        phase_id = phase["phase_id"]
        paths = {
            path
            for row in self.conn.execute(
                "SELECT f.path, f.test_path FROM files f "
                "JOIN modules m ON m.module_id = f.module_id WHERE m.phase_id = ?",
                (phase_id,),
            )
            for path in (row["path"], row["test_path"])
            if path
        }
        paths |= {
            row["path"]
            for row in self.conn.execute(
                "SELECT v.path FROM file_moves v JOIN files f ON f.file_id = v.file_id "
                "JOIN modules m ON m.module_id = f.module_id WHERE m.phase_id = ?",
                (phase_id,),
            )
        }
        goal = self.conn.execute(
            "SELECT goal FROM phase_goals WHERE phase_id = ?", (phase_id,)
        ).fetchone()
        summary = goal["goal"].splitlines()[0] if goal is not None else "approved phase"
        message = (
            f"{phase['name']}: {summary}\n\n"
            "Committed by sentinel-swarm when the phase was approved."
        )
        try:
            result = repo.commit_paths(
                self.repo_root, self.settings.base_branch, sorted(paths), message
            )
        except LedgerError as exc:
            result = {"committed": False, "reason": str(exc)}
        note = (
            f"committed phase {phase_id} as {result['sha']}"
            if result["committed"]
            else f"did not commit phase {phase_id}: {result['reason']}"
        )
        with write_tx(self.conn) as conn:
            row = conn.execute(
                "SELECT state FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            state = row["state"] if row is not None else "working"
            self._log_event(conn, agent_id, state, state, note)
        return result

    @staticmethod
    def _require_phase_unstarted(conn: sqlite3.Connection, phase_id: int) -> None:
        # Started means any trace of work: an agent (live or ended) in the phase, a module, or a
        # brief for the phase.
        for table, label in (
            ("agents", "an agent"),
            ("modules", "a module"),
            ("briefs", "a brief"),
        ):
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE phase_id = ? LIMIT 1", (phase_id,)
            ).fetchone()
            if row is not None:
                raise LedgerError(
                    f"phase {phase_id} already has {label}, so it has started and stays unlocked"
                )

    @staticmethod
    def _require_deps_approved(conn: sqlite3.Connection, phase_id: int) -> None:
        waiting = [
            f"{row['phase_id']} ({row['name']}, {row['state']})"
            for row in conn.execute(
                "SELECT p.phase_id, p.name, p.state FROM phase_deps d "
                "JOIN phases p ON p.phase_id = d.depends_on_phase_id "
                "WHERE d.phase_id = ? AND p.state != 'approved' ORDER BY p.ordinal",
                (phase_id,),
            )
        ]
        if waiting:
            raise LedgerError(
                f"phase {phase_id} waits on phase(s) that are not approved: "
                f"{', '.join(waiting)}. A phase unlocks once every phase it depends "
                "on is approved"
            )

    def _require_leads_released(self, conn: sqlite3.Connection, phase_id: int) -> None:
        live_leads = [
            row["name"]
            for row in conn.execute(
                "SELECT a.name FROM agents a JOIN modules m ON m.module_id = a.module_id "
                "WHERE m.phase_id = ? AND a.role = 'lead' AND a.ended_at IS NULL",
                (phase_id,),
            )
        ]
        if live_leads:
            raise LedgerError(
                f"release every Lead of the phase with agent_release first: {live_leads}"
            )
        self._require_phase_modules_reviewed(conn, phase_id)

    def _approve_phase(self, conn: sqlite3.Connection, phase_id: int) -> None:
        open_deferrals = conn.execute(
            "SELECT COUNT(*) AS n FROM deferrals d JOIN files f ON f.file_id = d.file_id "
            "JOIN modules m ON m.module_id = f.module_id "
            "WHERE m.phase_id = ? AND d.state = 'open'",
            (phase_id,),
        ).fetchone()["n"]
        if open_deferrals:
            raise LedgerError(
                f"{open_deferrals} deferral(s) in the phase are still open; the Manager "
                "decides them before approval releases it"
            )
        self._block_phase_approval_for_cr(conn, phase_id)
        phase_row = conn.execute(
            "SELECT handed_up_at FROM phases WHERE phase_id = ?", (phase_id,)
        ).fetchone()
        accepted_review = conn.execute(
            "SELECT 1 FROM reviews WHERE phase_id = ? AND kind = 'oracle' "
            "AND outcome = 'accepted' AND (? IS NULL OR created_at >= ?) LIMIT 1",
            (phase_id, phase_row["handed_up_at"], phase_row["handed_up_at"]),
        ).fetchone()
        if accepted_review is None:
            raise LedgerError(
                "no accepted Oracle phase_review of this phase exists since it was "
                "handed up; call phase_review first"
            )
        conn.execute(
            f"UPDATE phases SET state = 'approved', ended_at = {NOW} WHERE phase_id = ?",
            (phase_id,),
        )
        conn.execute(
            "UPDATE modules SET state = 'approved' WHERE phase_id = ? AND state != 'approved'",
            (phase_id,),
        )
        for row in conn.execute(
            "SELECT agent_id FROM agents WHERE ended_at IS NULL AND ("
            "phase_id = ? OR module_id IN (SELECT module_id FROM modules "
            "WHERE phase_id = ?) OR file_id IN (SELECT f.file_id FROM files f "
            "JOIN modules m ON m.module_id = f.module_id WHERE m.phase_id = ?))",
            (phase_id, phase_id, phase_id),
        ).fetchall():
            self._release_agent(conn, row["agent_id"], "phase approved")

    def plan_unlocked(self, caller: str, agent_id: str) -> list[dict]:
        conn = self.conn
        c = resolve(conn, caller, agent_id)
        rows = conn.execute(
            "SELECT * FROM phases WHERE run_id = ? AND state != 'approved' "
            "AND paused_at IS NULL ORDER BY ordinal",
            (c.run_id,),
        ).fetchall()

        if not rows:
            return []
        phase_ids = [row["phase_id"] for row in rows]
        waiting = {
            dep["phase_id"]
            for dep in conn.execute(
                "SELECT d.phase_id FROM phase_deps d "
                "JOIN phases p ON p.phase_id = d.depends_on_phase_id "
                f"WHERE p.state != 'approved' AND d.phase_id IN ({in_clause(phase_ids)})",
                phase_ids,
            )
        }
        return [dict(row) for row in rows if row["phase_id"] not in waiting]

    def module_add(
        self,
        caller: str,
        agent_id: str,
        phase_id: int,
        name: str,
        depends_on: list[int] | None = None,
    ) -> dict:
        depends_on = depends_on or []
        require_slug("module name", name)
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "manager")
            if c.phase_id != phase_id:
                raise LedgerError("a manager may only add modules to its own phase")
            outside = [
                dep_id
                for dep_id in depends_on
                if conn.execute(
                    "SELECT 1 FROM modules WHERE module_id = ? AND phase_id = ?",
                    (dep_id, phase_id),
                ).fetchone()
                is None
            ]
            if outside:
                raise LedgerError(
                    f"depends_on names module id(s) {outside} outside phase {phase_id}; a "
                    "module depends only on modules of its own phase. A dependency on another "
                    "phase belongs in the phase plan"
                )
            cur = conn.execute(
                "INSERT INTO modules (phase_id, name, state) VALUES (?, ?, 'planned')",
                (phase_id, name),
            )
            module_id = cur.lastrowid
            # The Manager's first module starts the phase, so no prompt step has to.
            conn.execute(
                "UPDATE phases SET state = 'working' WHERE phase_id = ? AND state = 'unlocked'",
                (phase_id,),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO module_deps (module_id, depends_on_module_id) VALUES (?, ?)",
                [(module_id, dep_id) for dep_id in depends_on],
            )

        module = row_dict(self.conn, "modules", "module_id", module_id)
        module["depends_on"] = list(depends_on)
        return module

    def brief_create(
        self,
        caller: str,
        agent_id: str,
        child_name: str,
        child_role: str,
        model: str,
        body: str,
        phase_id: int | None = None,
        module_id: int | None = None,
        file_id: int | None = None,
        finding_ids: list[int] | None = None,
        effort: str | None = None,
        contract: str | None = None,
        replaces: str | None = None,
        user_named: bool = False,
        kind: str | None = None,
        reason: str | None = None,
    ) -> dict:
        if kind is not None:
            if kind != "review":
                raise LedgerError(f"unknown brief kind {kind!r}; leave it out, or pass 'review'")
            if self.settings.review != "coder":
                raise LedgerError("a review brief needs `review: coder` in the settings file")
            if child_role != "coder":
                raise LedgerError("a review brief takes child_role='coder'")
            if body.strip() or contract:
                raise LedgerError(
                    "a review brief takes no body and no contract: the ledger writes them from "
                    "the original brief; pass body=''"
                )
            finding_ids = []
        if child_role == "driver":
            raise LedgerError(
                "a Driver starts only through drive_request(focus), which opens the "
                "exploration its findings belong to"
            )
        return self._write_brief(
            caller,
            agent_id,
            child_name,
            child_role,
            model,
            body,
            phase_id,
            module_id,
            file_id,
            finding_ids,
            effort,
            contract,
            replaces,
            user_named,
            review=kind == "review",
            review_reason=reason,
        )

    def _write_brief(
        self,
        caller: str,
        agent_id: str,
        child_name: str,
        child_role: str,
        model: str,
        body: str,
        phase_id: int | None = None,
        module_id: int | None = None,
        file_id: int | None = None,
        finding_ids: list[int] | None = None,
        effort: str | None = None,
        contract: str | None = None,
        replaces: str | None = None,
        user_named: bool = False,
        *,
        review: bool = False,
        review_reason: str | None = None,
    ) -> dict:
        if effort is not None and effort not in EFFORT_LEVELS:
            raise LedgerError(f"unknown effort {effort!r}; use one of {list(EFFORT_LEVELS)}")
        self._release_dead_holders(caller, agent_id, child_name)
        approved = self.settings.models.get(child_role, [])
        is_default = model == "default"
        if is_default:
            preferred = agentfiles.default_model(self.repo_root, child_role, approved)
            selected = preferred if preferred in approved else next(iter(approved), preferred)
            model = selected or model
        if not agentfiles.MODEL_NAME.fullmatch(model):
            raise LedgerError(f"{model!r} is not a model name")
        warning = None
        target_id = None
        if model not in approved and not user_named and not is_default:
            raise LedgerError(
                f"model {model!r} is not approved for {child_role!r}: pick one of "
                f"{approved}, or, when the user named {model!r} for this role in the PRD "
                "or a directive, pass user_named=true"
            )
        with self._release_tx() as conn:
            c = resolve(conn, caller, agent_id)
            if child_role not in child_roles_of(c.role):
                raise LedgerError(f"a {c.role!r} may not brief a {child_role!r}")
            if model not in approved and not is_default:
                if not _user_named(conn, c.run_id, model):
                    raise LedgerError(
                        f"the user did not name {model!r} in the run's PRD or a directive, so "
                        f"it stays off the list for {child_role!r}: pick one of {approved}"
                    )
                warning = (
                    f"{model} is not in models.{child_role} ({', '.join(approved) or 'empty'}). "
                    "It runs because the user named it; tell the user to add it to "
                    f"models.{child_role} in .claude/sentinel-swarm.local.md to approve it "
                    "for future runs"
                )
            self._check_child_scope(
                conn, c, child_role, child_name, phase_id, module_id, file_id, review=review
            )
            missing = self._missing_contracts(conn, child_role, module_id, file_id)
            if missing:
                raise LedgerError(
                    f"brief each dependency first, with its contract: {'; '.join(missing)} "
                    "has no contract on its latest brief. Helpers come before the files and "
                    "modules that use them; pass contract= on the helper's brief_create"
                )
            if (
                conn.execute(
                    "SELECT 1 FROM agents WHERE name = ? AND ended_at IS NULL", (child_name,)
                ).fetchone()
                is not None
            ):
                raise LedgerError(f"a live agent already holds the name {child_name!r}")
            if (
                conn.execute(
                    "SELECT 1 FROM briefs WHERE child_name = ? AND acked_at IS NULL "
                    "AND voided_at IS NULL AND (? IS NULL OR run_id = ?)",
                    (child_name, c.run_id, c.run_id),
                ).fetchone()
                is not None
            ):
                raise LedgerError(f"an unacked brief already exists for {child_name!r}")
            if replaces is not None:
                _require_replaceable(conn, c, child_role, replaces)
            if review:
                target_id = self._hand_file_to_reviewer(conn, c, file_id, child_name, review_reason)
            if finding_ids is None:
                if c.role == "oracle" and c.run_id is not None:
                    self._require_finding_ids(conn, c.run_id)
                finding_ids = self._inherited_finding_ids(conn, c.agent_id)
            if c.run_id is not None:
                self._block_fix_for_stops(conn, c.run_id, finding_ids)
                if child_role == "coder":
                    self._require_fix_claim(conn, c.run_id, file_id, finding_ids)

            cur = conn.execute(
                "INSERT INTO briefs "
                "(run_id, parent_agent_id, child_name, child_role, model, effort, body, "
                "phase_id, module_id, file_id, finding_ids_json, contract, replaces_agent_id, "
                "model_named_by_user, review_of_handoff_id, review_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    c.run_id,
                    c.agent_id,
                    child_name,
                    child_role,
                    model,
                    effort,
                    body,
                    phase_id if phase_id is not None else c.phase_id,
                    module_id if module_id is not None else c.module_id,
                    file_id if file_id is not None else c.file_id,
                    json.dumps(finding_ids) if finding_ids else None,
                    contract.strip() if contract and contract.strip() else None,
                    replaces,
                    1 if user_named else 0,
                    target_id,
                    review_reason if review else None,
                ),
            )
            brief_id = cur.lastrowid

        brief = row_dict(self.conn, "briefs", "brief_id", brief_id)
        if warning is not None:
            brief["warning"] = warning
        if child_role == "coder" and self.settings.review == "coder" and not review:
            brief["requirements"] = requirements_of(self.conn, brief["file_id"])[1]
        return brief

    def _hand_file_to_reviewer(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        file_id: int | None,
        child_name: str,
        reason: str | None,
    ) -> int:
        file_row = conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()
        handoff = reviewable_handoff(conn, c, file_row, child_name, reason)
        held = conn.execute(
            "SELECT path FROM files WHERE owner_agent_id = ? AND released_at IS NULL "
            "AND source_file_id IS NULL",
            (child_name,),
        ).fetchone()
        if held is not None:
            raise LedgerError(f"{child_name!r} already holds the live claim on {held['path']!r}")
        self._release_agent(conn, handoff["agent_id"], "review")
        conn.execute(
            "UPDATE files SET owner_agent_id = ? WHERE file_id = ? "
            "OR (source_file_id = ? AND released_at IS NULL)",
            (child_name, file_id, file_id),
        )
        return handoff["handoff_id"]

    def _check_child_scope(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        child_role: str,
        child_name: str,
        phase_id: int | None,
        module_id: int | None,
        file_id: int | None,
        *,
        review: bool = False,
    ) -> None:
        if child_role == "manager":
            phase = conn.execute(
                "SELECT * FROM phases WHERE phase_id = ? AND run_id = ?", (phase_id, c.run_id)
            ).fetchone()
            if phase is None:
                raise LedgerError(
                    f"a Manager brief needs the phase_id of a phase of this run, not {phase_id!r}"
                )
            if phase["state"] == "planned":
                raise LedgerError(
                    f"phase {phase_id} ({phase['name']}) is still planned; call "
                    "phase_update(phase_id, 'unlocked') once every phase it depends on is "
                    "approved, then brief its Manager"
                )
            expected = f"mgr-{phase['name']}"
        elif child_role == "lead":
            module = conn.execute(
                "SELECT m.*, p.ordinal FROM modules m JOIN phases p ON p.phase_id = m.phase_id "
                "WHERE m.module_id = ?",
                (module_id,),
            ).fetchone()
            if module is None or module["phase_id"] != c.phase_id:
                raise LedgerError(
                    f"a Lead brief needs the module_id of a module of your own phase "
                    f"{c.phase_id}, not {module_id!r}; add it with module_add first"
                )
            expected = f"lead-p{module['ordinal']}-{module['name']}"
        elif child_role == "coder":
            file_row = conn.execute(
                "SELECT f.*, m.name AS module_name, p.ordinal FROM files f "
                "JOIN modules m ON m.module_id = f.module_id "
                "JOIN phases p ON p.phase_id = m.phase_id WHERE f.file_id = ?",
                (file_id,),
            ).fetchone()
            if file_row is None or file_row["module_id"] != c.module_id:
                raise LedgerError(
                    f"a Coder brief needs the file_id of a file your module claimed, not "
                    f"{file_id!r}; call claim_file first"
                )
            if file_row["released_at"] is not None or (
                not review and file_row["owner_agent_id"] != child_name
            ):
                raise LedgerError(
                    f"file {file_id} ({file_row['path']}) has no live claim for "
                    f"{child_name!r}; call claim_file(path, test_path, for_name="
                    f"{child_name!r}) first, or release_file and claim it again for a new Coder"
                )
            require_coder_name(child_name, file_row["ordinal"], file_row["module_name"])
            return
        else:
            return
        if child_name != expected:
            raise LedgerError(
                f"this {child_role} must be named {expected!r}, not {child_name!r}. Names "
                "are mgr-<phase name>, lead-p<ordinal>-<module>, and "
                "coder-p<ordinal>-<module>-<file slug>"
            )

    def _missing_contracts(
        self,
        conn: sqlite3.Connection,
        child_role: str,
        module_id: int | None,
        file_id: int | None,
    ) -> list[str]:
        return [
            f"{dep['label']} (id {dep['id']})"
            for dep in self._dependencies(conn, child_role, module_id, file_id)
            if not dep["contract"]
        ]

    def _dependencies(
        self,
        conn: sqlite3.Connection,
        child_role: str,
        module_id: int | None,
        file_id: int | None,
    ) -> list[dict]:
        if child_role == "coder" and file_id is not None:
            rows = conn.execute(
                "SELECT f.file_id AS id, f.path AS label FROM file_deps d "
                "JOIN files f ON f.file_id = d.depends_on_file_id WHERE d.file_id = ? "
                "ORDER BY f.file_id",
                (file_id,),
            ).fetchall()
            column = "file_id"
        elif child_role == "lead" and module_id is not None:
            rows = conn.execute(
                "SELECT m.module_id AS id, m.name AS label FROM module_deps d "
                "JOIN modules m ON m.module_id = d.depends_on_module_id WHERE d.module_id = ? "
                "ORDER BY m.module_id",
                (module_id,),
            ).fetchall()
            column = "module_id"
        else:
            return []
        deps = []
        for row in rows:
            latest = conn.execute(
                f"SELECT contract FROM briefs WHERE {column} = ? AND child_role = ? "
                "AND voided_at IS NULL AND review_of_handoff_id IS NULL "
                "ORDER BY brief_id DESC LIMIT 1",
                (row["id"], child_role),
            ).fetchone()
            contract = latest["contract"] if latest is not None else None
            deps.append({"id": row["id"], "label": row["label"], "contract": contract})
        return deps

    def _inherited_finding_ids(self, conn: sqlite3.Connection, agent_id: str) -> list[int]:
        row = conn.execute(
            "SELECT finding_ids_json FROM briefs WHERE acked_by_agent_id = ? "
            "ORDER BY brief_id DESC LIMIT 1",
            (agent_id,),
        ).fetchone()
        return json.loads(row["finding_ids_json"]) if row and row["finding_ids_json"] else []

    def brief_get(self, caller_name: str, child_name: str) -> dict:
        del caller_name
        row = self.conn.execute(
            "SELECT * FROM briefs WHERE child_name = ? AND voided_at IS NULL "
            "ORDER BY created_at DESC, brief_id DESC LIMIT 1",
            (child_name,),
        ).fetchone()
        if row is None:
            raise LedgerError(f"no brief found for {child_name!r}")
        brief = dict(row)
        brief["findings"] = findings_named(
            self.conn, json.loads(brief["finding_ids_json"] or "[]"), evidence=True
        )
        brief["returned_review"] = self.returned_review(brief)
        brief["depends_on_contracts"] = [
            {"id": dep["id"], "name": dep["label"], "contract": dep["contract"]}
            for dep in self._dependencies(
                self.conn, brief["child_role"], brief["module_id"], brief["file_id"]
            )
        ]
        if brief["review_of_handoff_id"] is not None:
            self._fill_review_brief(brief)
        elif brief["child_role"] == "coder" and self.settings.review == "coder":
            brief["review_note"] = AUTHOR_NOTE
        return brief

    def _fill_review_brief(self, brief: dict) -> None:
        file_row = row_dict(self.conn, "files", "file_id", brief["file_id"])
        finding_ids, requirements = requirements_of(self.conn, brief["file_id"])
        agent = brief["acked_by_agent_id"]
        active = agent is None or active_review(self.conn, agent) is not None
        brief["body"] = INSTRUCTIONS if active else HANDED_OFF
        brief["path"] = file_row["path"]
        brief["test_path"] = file_row["test_path"]
        brief["requirements"] = requirements
        brief["findings"] = findings_named(self.conn, finding_ids, evidence=True)

    def brief_read(self, agent_id: str, child_name: str) -> bool:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                f"UPDATE briefs SET last_read_by_child_at = {NOW} WHERE brief_id = ("
                "SELECT b.brief_id FROM briefs b JOIN agents a ON a.agent_id = ? "
                "AND a.name = b.child_name AND a.ended_at IS NULL "
                "WHERE b.child_name = ? ORDER BY b.created_at DESC, b.brief_id DESC LIMIT 1)",
                (agent_id, child_name),
            )
        return cur.rowcount > 0

    def brief_ack(self, caller: str, agent_id: str) -> dict:
        with write_tx(self.conn) as conn:
            brief_row = conn.execute(
                "SELECT * FROM briefs WHERE child_name = ? AND acked_at IS NULL "
                "AND voided_at IS NULL ORDER BY created_at DESC, brief_id DESC LIMIT 1",
                (caller,),
            ).fetchone()
            if brief_row is None:
                raise LedgerError(f"no unacked brief for {caller!r}")

            existing = conn.execute(
                "SELECT * FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if existing is not None and existing["state"] != "registered":
                raise LedgerError(f"agent_id {agent_id!r} is already bound")
            if existing is not None and existing["session_name"] and existing["name"] != caller:
                raise LedgerError(
                    f"agent_id {agent_id!r} was spawned as {existing['name']!r}, not {caller!r}"
                )

            if (
                conn.execute(
                    "SELECT 1 FROM agents WHERE name = ? AND ended_at IS NULL AND agent_id != ?",
                    (caller, agent_id),
                ).fetchone()
                is not None
            ):
                raise LedgerError(f"a live agent already holds the name {caller!r}")

            role = brief_row["child_role"]
            runtime = self.settings.runtime.get(role)
            from_state = existing["state"] if existing is not None else None

            if existing is None:
                conn.execute(
                    "INSERT INTO agents "
                    "(agent_id, name, role, runtime, model, parent_agent_id, "
                    "run_id, phase_id, module_id, file_id, state, started_at) "
                    f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'working', {NOW})",
                    (
                        agent_id,
                        caller,
                        role,
                        runtime,
                        brief_row["model"],
                        brief_row["parent_agent_id"],
                        brief_row["run_id"],
                        brief_row["phase_id"],
                        brief_row["module_id"],
                        brief_row["file_id"],
                    ),
                )
            else:
                conn.execute(
                    "UPDATE agents SET name = ?, role = ?, runtime = COALESCE(runtime, ?), "
                    "model = ?, parent_agent_id = ?, run_id = ?, phase_id = ?, module_id = ?, "
                    f"file_id = ?, state = 'working', started_at = {NOW} WHERE agent_id = ?",
                    (
                        caller,
                        role,
                        runtime,
                        brief_row["model"],
                        brief_row["parent_agent_id"],
                        brief_row["run_id"],
                        brief_row["phase_id"],
                        brief_row["module_id"],
                        brief_row["file_id"],
                        agent_id,
                    ),
                )

            conn.execute(
                f"UPDATE briefs SET acked_by_agent_id = ?, acked_at = {NOW} WHERE brief_id = ?",
                (agent_id, brief_row["brief_id"]),
            )
            self._log_event(conn, agent_id, from_state, "working", "brief_ack")
            for old_id in _replaced_ids(conn, brief_row, agent_id):
                self._repoint_children(conn, old_id, agent_id)

        return self._agent_dict(agent_id)

    def agent_heartbeat(self, agent_id: str, activity: str | None = None) -> dict:
        with write_tx(self.conn) as conn:
            if (
                conn.execute("SELECT 1 FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
                is None
            ):
                return {"known": False}
            conn.execute(
                f"UPDATE agents SET last_heartbeat_at = {NOW}, "
                "current_activity = COALESCE(?, current_activity) WHERE agent_id = ?",
                (activity, agent_id),
            )

        return {"known": True, "agent_id": agent_id, "current_activity": activity}

    def background_counted(self, agent_id: str, count: int) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE agents SET background_tasks = ?, background_stopped_at = {NOW} "
                "WHERE agent_id = ?",
                (count, agent_id),
            )

    def background_started(self, agent_id: str, fired_at: str | None) -> None:
        # A post sent without waiting can land after the Stop whose count already holds its task.
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE agents SET background_tasks = COALESCE(background_tasks, 0) + 1 "
                "WHERE agent_id = ? AND (? IS NULL OR background_stopped_at IS NULL "
                "OR background_stopped_at < ?)",
                (agent_id, fired_at, fired_at),
            )

    def agent_stop(
        self,
        agent_id: str,
        transcript_path: str | None = None,
        tokens: dict | None = None,
        end_reason: str | None = None,
    ) -> dict:
        with write_tx(self.conn) as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if row is None:
                return {"ended": False, "state": "unknown"}

            set_clauses: list[str] = []
            params: list[object] = []
            for column in (*_TOKEN_COLUMNS, "actual_model"):
                value = (tokens or {}).get(column)
                if value is not None or (column == "cost_usd" and column in (tokens or {})):
                    set_clauses.append(f"{column} = ?")
                    params.append(value)
            if transcript_path is not None:
                set_clauses.append("transcript_path = ?")
                params.append(transcript_path)

            if row["state"] == "released":
                if row["ended_at"] is None:
                    set_clauses.append(f"ended_at = {NOW}")
                    self._log_event(conn, agent_id, row["state"], row["state"], "agent_stop")
                if end_reason is not None:
                    set_clauses.append("end_reason = ?")
                    params.append(end_reason)
                if set_clauses:
                    conn.execute(
                        f"UPDATE agents SET {', '.join(set_clauses)} WHERE agent_id = ?",
                        (*params, agent_id),
                    )
                return self._agent_dict(agent_id) | {"ended": True}

            set_clauses.append(f"last_heartbeat_at = {NOW}")
            conn.execute(
                f"UPDATE agents SET {', '.join(set_clauses)} WHERE agent_id = ?",
                (*params, agent_id),
            )
            return {"ended": False, "state": row["state"]}

    def agent_release(self, caller: str, agent_id: str, target_agent_id: str) -> dict:
        with self._release_tx() as conn:
            c = resolve(conn, caller, agent_id)
            target = self._release_target(conn, c, target_agent_id)
            if target is None:
                return self._cancel_queued(conn, c, target_agent_id)
            if target["parent_agent_id"] != c.agent_id and not (
                c.role == "oracle" and _parent_ended(conn, target)
            ):
                raise LedgerError(
                    f"{caller!r} is not the parent of {target_agent_id!r}; the Oracle may also "
                    "release an agent whose parent has ended"
                )
            self._release_agent(conn, target["agent_id"], "agent_release")

        return self._agent_dict(target["agent_id"])

    def _release_dead_holders(self, caller: str, agent_id: str, child_name: str) -> None:
        c = resolve(self.conn, caller, agent_id)
        holders = [
            row
            for row in self.conn.execute(
                "SELECT * FROM agents WHERE name = ? AND ended_at IS NULL AND run_id IS ? "
                "AND session_name IS NOT NULL AND role != 'oracle'",
                (child_name, c.run_id),
            )
            if row["agent_id"] != c.agent_id
            and (
                row["parent_agent_id"] == c.agent_id
                or (c.role == "oracle" and _parent_ended(self.conn, row))
            )
            and not self._resuming(dict(row))
        ]
        if not holders:
            return
        try:
            listing = sessions.list_sessions(retry=True)
        except sessions.ConfigParseError as exc:
            raise self.pause_for_config(exc) from exc
        except LedgerError:
            return
        gone = [
            row
            for row in holders
            if not sessions.agent_running(
                sessions.find_session(listing, row["agent_id"]), dict(row)
            )
        ]
        if not gone:
            return
        with self._release_tx() as conn:
            for row in gone:
                self._release_agent(
                    conn,
                    row["agent_id"],
                    f"brief_create by {caller}: its session is not running, and a replacement "
                    f"is briefed under the name {child_name}",
                )

    @staticmethod
    def _release_target(conn: sqlite3.Connection, c: Caller, ref: str) -> sqlite3.Row | None:
        row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (ref,)).fetchone()
        if row is not None or c.run_id is None:
            return row
        return conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL "
            "AND (name = ? OR session_name = ?) ORDER BY started_at DESC LIMIT 1",
            (c.run_id, ref, ref),
        ).fetchone()

    @staticmethod
    def _cancel_queued(conn: sqlite3.Connection, c: Caller, child_name: str) -> dict:
        queued = conn.execute(
            "SELECT * FROM spawn_queue WHERE child_name = ? AND state = 'queued' "
            "AND parent_agent_id = ?",
            (child_name, c.agent_id),
        ).fetchone()
        if queued is None:
            return Ledger._void_unacked_brief(conn, c, child_name)
        conn.execute(
            "UPDATE spawn_queue SET state = 'dropped', reason = ? WHERE queue_id = ?",
            (f"agent_release by {c.name}", queued["queue_id"]),
        )
        return {
            "child_name": child_name,
            "dropped": True,
            "next": (
                f"The queued spawn of {child_name} is cancelled. Its brief and file claim "
                "stay; call agent_spawn to queue it again."
            ),
        }

    @staticmethod
    def _void_unacked_brief(conn: sqlite3.Connection, c: Caller, child_name: str) -> dict:
        brief = conn.execute(
            "SELECT brief_id FROM briefs WHERE child_name = ? AND parent_agent_id = ? "
            "AND run_id IS ? AND acked_at IS NULL AND voided_at IS NULL "
            "ORDER BY brief_id DESC LIMIT 1",
            (child_name, c.agent_id, c.run_id),
        ).fetchone()
        if brief is None:
            raise LedgerError(f"unknown agent_id {child_name!r}")
        conn.execute(
            f"UPDATE briefs SET voided_at = {NOW} WHERE brief_id = ?", (brief["brief_id"],)
        )
        conn.execute(
            "UPDATE files SET owner_agent_id = (SELECT a.name FROM briefs b "
            "JOIN handoffs h ON h.handoff_id = b.review_of_handoff_id "
            "JOIN agents a ON a.agent_id = h.agent_id WHERE b.brief_id = ?) "
            "WHERE owner_agent_id = ? AND released_at IS NULL AND EXISTS (SELECT 1 FROM briefs b "
            "WHERE b.brief_id = ? AND b.review_of_handoff_id IS NOT NULL)",
            (brief["brief_id"], child_name, brief["brief_id"]),
        )
        return {
            "child_name": child_name,
            "voided": True,
            "next": (
                f"The unacknowledged brief for {child_name} is voided. Its file claim stays; "
                "call brief_create to brief the name again, or release_file to drop the claim."
            ),
        }

    def agent_spawn(self, caller: str, agent_id: str, child_name: str) -> dict:
        c = resolve(self.conn, caller, agent_id)
        queued = self._queued_entry(child_name)
        if queued is not None and queued["parent_agent_id"] == c.agent_id:
            return self._queued_result(queued)
        brief = self._spawn_brief(c, caller, child_name)
        self._require_spawnable(brief, child_name)
        if self._run_paused(brief["run_id"]):
            return self._queue_spawn(brief, c.agent_id, "the run is paused")

        session_name = self.session_name(brief["run_id"], child_name)
        try:
            listing = sessions.list_sessions(retry=True)
        except sessions.ConfigParseError as exc:
            raise self.pause_for_config(exc) from exc
        if session_name in sessions.live_names(listing):
            raise LedgerError(f"a running session already has the name {session_name!r}")
        try:
            self._require_spawn_slot(brief)
        except SpawnDeferred as exc:
            return self._queue_spawn(brief, c.agent_id, str(exc))
        reason = self._queue_reason(brief)
        if reason is not None:
            return self._queue_spawn(brief, c.agent_id, reason)
        return self._start_child(brief, c.agent_id, session_name)

    def _start_child(self, brief: sqlite3.Row, parent_id: str, session_name: str) -> dict:
        child_name = brief["child_name"]
        role = brief["child_role"]
        effort = brief["effort"] or self.settings.effort.get(role)
        options = self._session_options(role, brief["model"], effort)
        prompt = f"You are {child_name}. Read your brief from the swarm ledger and follow it."
        try:
            bg_id, session_id = sessions.spawn(prompt, session_name, options, cwd=self.repo_root)
        except sessions.ConfigParseError as exc:
            raise self.pause_for_config(exc) from exc

        with write_tx(self.conn) as conn:
            conn.execute(
                "INSERT INTO agents (agent_id, name, role, runtime, model, effort, "
                "parent_agent_id, run_id, phase_id, module_id, file_id, state, session_name, "
                f"bg_id, started_at) VALUES (?, ?, ?, 'session', ?, ?, ?, ?, ?, ?, ?, "
                f"'registered', ?, ?, {NOW})",
                (
                    session_id,
                    child_name,
                    role,
                    brief["model"],
                    effort,
                    parent_id,
                    brief["run_id"],
                    brief["phase_id"],
                    brief["module_id"],
                    brief["file_id"],
                    session_name,
                    bg_id,
                ),
            )
            self._log_event(
                conn, session_id, None, "registered", f"agent_spawn: {session_name} ({bg_id})"
            )

        spawned = self._agent_dict(session_id)
        return {
            key: value
            for key, value in spawned.items()
            if value is not None and key != "settings_json"
        }

    def _run_paused(self, run_id: int | None) -> bool:
        row = self.conn.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return row is not None and row["state"] == "paused"

    def _spawn_brief(self, c: Caller, caller: str, child_name: str) -> sqlite3.Row:
        brief = self.conn.execute(
            "SELECT * FROM briefs WHERE child_name = ? AND acked_at IS NULL "
            "AND voided_at IS NULL ORDER BY created_at DESC, brief_id DESC LIMIT 1",
            (child_name,),
        ).fetchone()
        if brief is None:
            raise LedgerError(
                f"no unacknowledged brief for {child_name!r}; call brief_create first"
            )
        if brief["parent_agent_id"] != c.agent_id or brief["child_role"] not in child_roles_of(
            c.role
        ):
            raise LedgerError(f"{caller!r} is not the parent named in the brief for {child_name!r}")
        return brief

    def _require_spawnable(self, brief: sqlite3.Row, child_name: str) -> None:
        if brief["child_role"] == "manager":
            phase = self.conn.execute(
                "SELECT name, state FROM phases WHERE phase_id = ?", (brief["phase_id"],)
            ).fetchone()
            if phase is None or phase["state"] == "planned":
                raise LedgerError(
                    f"phase {brief['phase_id']} is not unlocked; call phase_update(phase_id, "
                    "'unlocked') once every phase it depends on is approved"
                )
        self._block_fix_for_stops(
            self.conn, brief["run_id"], json.loads(brief["finding_ids_json"] or "[]")
        )
        if brief["child_role"] == "manager":
            run_row = self.conn.execute(
                "SELECT repo_checked_at FROM runs WHERE run_id = ?", (brief["run_id"],)
            ).fetchone()
            if run_row is None or run_row["repo_checked_at"] is None:
                raise LedgerError(
                    "call repo_check first; create a branch or ask the user as its advice says"
                )
        if brief["phase_id"] is not None:
            paused = self.conn.execute(
                "SELECT pause_reason FROM phases WHERE phase_id = ? AND paused_at IS NOT NULL",
                (brief["phase_id"],),
            ).fetchone()
            if paused is not None:
                raise SpawnDeferred(
                    f"phase {brief['phase_id']} is paused: {paused['pause_reason']}; call "
                    "phase_resume before spawning into it"
                )
        if brief["child_role"] == "coder":
            claim = self.conn.execute(
                "SELECT 1 FROM files WHERE file_id = ? AND owner_agent_id = ? "
                "AND released_at IS NULL",
                (brief["file_id"], child_name),
            ).fetchone()
            if claim is None:
                raise LedgerError(
                    f"file {brief['file_id']} has no live claim for {child_name!r}: its claim "
                    "was released, so the Coder would start with nothing it may write"
                )
        spawned = self.conn.execute(
            "SELECT session_name FROM agents WHERE name = ? AND ended_at IS NULL", (child_name,)
        ).fetchone()
        if spawned is not None:
            raise LedgerError(
                f"{child_name!r} already runs as session {spawned['session_name']!r}; wait for its "
                "brief_ack, or call agent_resume if that session stopped"
            )

    def _require_spawn_slot(self, brief: sqlite3.Row) -> None:
        role = brief["child_role"]
        cap = self.settings.parallelism_cap
        if cap is not None:
            live = self.conn.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE run_id = ? AND ended_at IS NULL",
                (brief["run_id"],),
            ).fetchone()["n"]
            if live >= cap:
                raise SpawnDeferred(
                    f"the parallelism cap of {cap} is reached ({live} live sessions in this run)"
                )
        role_cap = self.settings.role_parallelism_cap.get(role)
        if role_cap is not None:
            live_role = self.conn.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE run_id = ? AND role = ? "
                "AND ended_at IS NULL",
                (brief["run_id"], role),
            ).fetchone()["n"]
            if live_role >= role_cap:
                raise SpawnDeferred(
                    f"the {role} parallelism cap of {role_cap} is reached ({live_role} live "
                    f"{role} sessions)"
                )

    def session_name(self, run_id: int, child_name: str) -> str:
        started_at = self.conn.execute(
            "SELECT started_at FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()["started_at"]
        return session_name_for(self.repo_root, run_id, child_name, run_stamp(started_at))

    def _session_options(
        self, role: str, model: str | None, effort: str | None = None
    ) -> list[str]:
        # Imported here: serve pulls in urllib, and every hook subprocess imports this module.
        from . import serve

        return agentfiles.session_options(
            self.repo_root,
            role,
            model,
            serve.server_url(self.repo_root),
            effort=effort or self.settings.effort.get(role),
            prompt_cache_ttl=self.settings.prompt_cache_ttl.get(role),
            permission_mode=self.settings.permission_mode.get(role),
        )

    def _resume_options(self, role: str, model: str | None, effort: str | None = None) -> list[str]:
        # A resume still goes ahead without them: the host's installed plugin supplies the
        # ledger server, and a wake-up matters more than the exact launch flags.
        try:
            return self._session_options(role, model, effort)
        except LedgerError:
            return []

    def agent_resume(self, caller: str, agent_id: str, target_name: str) -> dict:
        c = resolve(self.conn, caller, agent_id)
        if self._run_paused(c.run_id):
            raise LedgerError(
                "the run is paused; end your turn, and resume agents after it resumes"
            )
        target = self.conn.execute(
            "SELECT * FROM agents WHERE run_id = ? AND name = ? AND ended_at IS NULL",
            (c.run_id, target_name),
        ).fetchone()
        if target is None:
            raise LedgerError(f"no live agent named {target_name!r} in this run")
        if target["agent_id"] == c.agent_id:
            raise LedgerError("an agent cannot resume its own session")
        if not target["session_name"]:
            raise LedgerError(
                f"{target_name!r} has no recorded session, so agent_resume cannot wake it: "
                "a resume without one starts a fresh session"
            )
        try:
            listing = sessions.list_sessions(retry=True)
        except sessions.ConfigParseError as exc:
            raise self.pause_for_config(exc) from exc
        own = sessions.find_session(listing, target["agent_id"])
        if sessions.agent_running(own, dict(target)):
            raise LedgerError(self._still_running(target))
        others = [e for e in listing if e.get("sessionId") != target["agent_id"]]
        moved = sessions.resumed_entry(others, None, target["session_name"])
        if moved is not None:
            return self._adopted_result(target["agent_id"], str(moved["sessionId"]))
        try:
            return self.resume_agent(target, f"agent_resume by {c.name}")
        except ResumeDeferred as exc:
            return self._defer_resume(target, str(exc))
        except NoConversation as exc:
            raise LedgerError(str(exc)) from exc

    def _still_running(self, target: sqlite3.Row) -> str:
        label = target["session_name"] or target["agent_id"]
        running = f"{target['name']!r} is still running as {label!r}"
        parent = self._row(target["parent_agent_id"] or "")
        if target["state"] == "working" and (parent is None or parent["role"] != "oracle"):
            return f"{running} and is working; no wake-up is needed"
        with write_tx(self.conn) as conn:
            wake.allow_text(conn, target["run_id"], label, wake.WAKE_TEXT)
        return f"{running}; wake it with {wake.wake_call(label)} instead"

    def _adopted_result(self, old_id: str, new_id: str) -> dict:
        current = self.adopt_resumed(old_id, new_id)
        return {
            "agent": self._agent_dict(current),
            "message": None,
            "wakeups_sent": 0,
            "session_id": current,
            "reachable": True,
            "rekeyed_from": old_id,
        }

    def _defer_resume(self, target: sqlite3.Row, reason: str) -> dict:
        agent_id = target["agent_id"]
        with write_tx(self.conn) as conn:
            pending = conn.execute(
                "SELECT 1 FROM wakeups WHERE from_agent_id = ? AND to_agent_id = ? "
                "AND reason = ? AND sent_at IS NULL",
                (agent_id, agent_id, _DEFERRED_RESUME),
            ).fetchone()
            if pending is None:
                conn.execute(
                    "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, "
                    "to_session_name, reason, pointer) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        target["run_id"],
                        agent_id,
                        agent_id,
                        target["name"],
                        target["session_name"],
                        _DEFERRED_RESUME,
                        _RESUME_POINTER,
                    ),
                )
        self._park(agent_id, WAITING_FOR_MEMORY)
        return {
            "agent": self._agent_dict(agent_id),
            "message": None,
            "wakeups_sent": 0,
            "session_id": agent_id,
            "reachable": False,
            "deferred": True,
            "reason": reason,
            "next": (
                f"{target['name']} stays parked: {reason}. The ledger retries when memory "
                "frees and resumes it with its pointer; do not call agent_resume for it again."
            ),
        }

    def resume_agent(self, target: sqlite3.Row | None, reason: str) -> dict:
        if target is None:
            raise ResumeClaimed("the agent was re-keyed or ended before its resume started")
        old_id = target["agent_id"]
        if not rekey.claim_resume(self.conn, old_id):
            raise ResumeClaimed(
                f"{target['name']!r} is already being resumed; its wake-ups reach it once it "
                "is back"
            )
        try:
            return self._resume_claimed(old_id, reason)
        except BaseException:
            rekey.release_resume(self.conn, old_id)
            raise

    def _resume_claimed(self, old_id: str, reason: str) -> dict:
        target = self._row(old_id)
        if target is None or target["ended_at"] is not None:
            raise ResumeClaimed("the agent was re-keyed or ended before its resume started")
        try:
            listing: list[dict] | None = sessions.list_sessions(retry=True)
        except LedgerError:
            listing = None
        if listing is not None:
            if sessions.agent_running(sessions.find_session(listing, old_id), dict(target)):
                raise ResumeClaimed(self._still_running(target))
            others = [e for e in listing if e.get("sessionId") != old_id]
            moved = sessions.resumed_entry(others, None, target["session_name"])
            if moved is not None:
                return self._adopted_result(old_id, str(moved["sessionId"]))
        source = sessions.resume_source(dict(target))
        if source is None:
            self._log_resume_failure(old_id, sessions.NO_CONVERSATION, once=True)
            raise NoConversation(
                f"{target['name']!r} has no conversation left to resume: no session id of it "
                "has a transcript. Release it with agent_release and brief a replacement "
                "under the same name"
            )
        if listing is not None:
            self.reowe_unreceived(old_id)
        short = self._reserve(target["role"])
        if short is not None:
            raise ResumeDeferred(short)
        owed = dict_rows(
            self.conn.execute(
                "SELECT * FROM wakeups WHERE to_agent_id = ? AND sent_at IS NULL "
                "ORDER BY wakeup_id",
                (old_id,),
            )
        )
        message = wake.timed(
            " ".join(dict.fromkeys(w["pointer"] for w in owed)) or _RESUME_POINTER,
            wake.signal_for(self.conn, old_id),
        )
        with write_tx(self.conn) as conn:
            conn.execute(
                f"UPDATE agents SET last_resume_at = {NOW}, last_resume_detail = NULL "
                "WHERE agent_id = ?",
                (old_id,),
            )
        try:
            bg_id = sessions.resume(
                source,
                message,
                cwd=self.repo_root,
                name=target["session_name"],
                options=self._resume_options(target["role"], target["model"], target["effort"]),
            )
        except LedgerError as exc:
            with write_tx(self.conn) as conn:
                conn.execute(
                    "UPDATE agents SET last_resume_at = NULL, last_resume_detail = NULL "
                    "WHERE agent_id = ?",
                    (old_id,),
                )
            if isinstance(exc, sessions.ConfigParseError):
                raise self.pause_for_config(exc) from exc
            self._log_resume_failure(old_id, str(exc))
            raise
        code, stderr = sessions.last_run_report()
        ran = f"claude --resume --bg exit code {code}" + (f", stderr: {stderr}" if stderr else "")
        with write_tx(self.conn) as conn:
            if bg_id is not None:
                conn.execute("UPDATE agents SET bg_id = ? WHERE agent_id = ?", (bg_id, old_id))
            self._log_event(
                conn, old_id, target["state"], target["state"], f"{reason}: {message} ({ran})"
            )

        new_id = sessions.wait_for_resumed(bg_id, target["session_name"])
        current = self.adopt_resumed(old_id, new_id) if new_id is not None else old_id
        sent = 0
        if new_id is not None:
            sent = self._mark_resume_sent([w["wakeup_id"] for w in owed])
            seen = f"the session registered as {new_id[:8]} at {format_stamp(utcnow())}"
        else:
            seen = "the session did not appear in claude agents --json while the ledger polled"
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE agents SET last_resume_detail = ? WHERE agent_id = ?",
                (f"{ran}; {seen}", current),
            )
        return {
            "agent": self._agent_dict(current),
            "message": message,
            "wakeups_sent": sent,
            "session_id": current,
            "reachable": new_id is not None,
        }

    def _log_resume_failure(self, agent_id: str, why: str, *, once: bool = False) -> None:
        with write_tx(self.conn) as conn:
            last = conn.execute(
                "SELECT reason FROM agent_events WHERE agent_id = ? AND to_state = 'resume_failed' "
                "ORDER BY event_id DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
            if not once or last is None or last["reason"] != why:
                self._log_event(conn, agent_id, None, "resume_failed", why)

    def _mark_resume_sent(self, wakeup_ids: list[int]) -> int:
        if not wakeup_ids:
            return 0
        with write_tx(self.conn) as conn:
            senders = [
                row["from_agent_id"]
                for row in conn.execute(
                    "SELECT DISTINCT from_agent_id FROM wakeups WHERE sent_at IS NULL "
                    f"AND wakeup_id IN ({in_clause(wakeup_ids)})",
                    wakeup_ids,
                )
            ]
            cur = conn.execute(
                f"UPDATE wakeups SET sent_at = {NOW} WHERE sent_at IS NULL "
                f"AND wakeup_id IN ({in_clause(wakeup_ids)})",
                wakeup_ids,
            )
        for sender in senders:
            self.release_closed_driver(sender)
        return cur.rowcount

    def adopt_resumed(self, old_id: str, new_id: str) -> str:
        with write_tx(self.conn) as conn:
            rekeyed = rekey.adopt(conn, old_id, new_id)
        if rekeyed:
            rekey.stop_earlier_sessions(self.conn, new_id)
        return new_id

    def adopt_session(
        self, session_id: str | None, *, use_listing: bool = False, unpark: bool = False
    ) -> str | None:
        if not session_id:
            return None
        known = self.conn.execute(
            "SELECT state FROM agents WHERE agent_id = ?", (session_id,)
        ).fetchone()
        if known is not None:
            if unpark and known["state"] == "parked":
                self.unpark(session_id, "its session sent a hook")
            return None
        pending = dict_rows(
            self.conn.execute(
                "SELECT agent_id, bg_id, session_name FROM agents WHERE ended_at IS NULL "
                "AND resume_started_at IS NOT NULL"
            )
        )
        match = next((a for a in pending if a["bg_id"] and session_id[:8] == a["bg_id"]), None)
        if match is None and use_listing and self.resume_pending():
            try:
                entry = sessions.find_session(sessions.list_sessions(), session_id)
            except LedgerError:
                entry = None
            name = entry.get("name") if entry is not None else None
            match = next((a for a in pending if name and a["session_name"] == name), None)
        if match is None:
            return None
        return self.adopt_resumed(match["agent_id"], session_id)

    def resume_pending(self) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM agents WHERE ended_at IS NULL AND resume_started_at >= "
            f"strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-{rekey.RESUME_WINDOW_S} seconds')"
        ).fetchone()
        return row is not None

    def _owe_wakeup(
        self,
        conn: sqlite3.Connection,
        c: Caller,
        to_agent_id: str | None,
        reason: str,
        pointer: str,
        holdable: bool = False,
    ) -> dict | None:
        if to_agent_id is None or to_agent_id == c.agent_id:
            return None
        target = conn.execute(
            "SELECT * FROM agents WHERE agent_id = ? AND ended_at IS NULL", (to_agent_id,)
        ).fetchone()
        if target is None or not target["session_name"]:
            return None
        hold = holdable and wake.descendants_working(conn, to_agent_id, c.agent_id)
        cur = conn.execute(
            "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
            "reason, pointer, hold) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                c.run_id,
                c.agent_id,
                to_agent_id,
                target["name"],
                target["session_name"],
                reason,
                pointer,
                int(hold),
            ),
        )
        wakeup_id = int(cur.lastrowid or 0)
        if not hold:
            wake.absorb_held(conn, to_agent_id, wakeup_id)
        return row_dict(conn, "wakeups", "wakeup_id", wakeup_id)

    def next_step(self, wakeup: dict | None) -> str | None:
        if wakeup is None:
            return None
        if wakeup["hold"] == 1:
            return wake.held_step(wakeup["to_name"])
        if self.is_mod_session(wakeup["from_agent_id"]):
            return wake.mod_step(wakeup)
        return self.wake_step(wakeup)

    def mod_session(self, session_id: str) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO mod_sessions (session_id) VALUES (?)", (session_id,)
            )

    def is_mod_session(self, session_id: str | None) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM mod_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return row is not None

    def wake_step(self, wakeup: dict) -> str:
        return wake.route_wakeup(
            wakeup,
            live=self._is_live(wakeup["to_agent_id"]),
            signal=wake.signal_for(self.conn, wakeup["to_agent_id"]),
        ).next

    def _is_live(self, session_id: str) -> bool | None:
        try:
            return sessions.is_live(session_id)
        except LedgerError:
            return None

    def release_held(self) -> None:
        # Every session polls, so a ledger with nothing held takes no write lock.
        if self.conn.execute(
            "SELECT 1 FROM wakeups WHERE hold > 0 AND sent_at IS NULL LIMIT 1"
        ).fetchone():
            with write_tx(self.conn) as conn:
                wake.release_held(conn)

    def owed_wakeups(self, agent_id: str) -> list[dict]:
        self.release_held()
        return dict_rows(
            self.conn.execute(
                "SELECT w.* FROM wakeups w JOIN agents a ON a.agent_id = w.to_agent_id "
                "WHERE w.from_agent_id = ? AND w.to_agent_id != w.from_agent_id "
                "AND w.sent_at IS NULL AND a.ended_at IS NULL "
                # A reader with the mod takes a released wake-up from its own poll; a send
                # from here as well would wake it twice.
                "AND (w.hold = 0 OR (w.hold = 2 AND NOT EXISTS (SELECT 1 FROM mod_sessions m "
                "WHERE m.session_id = w.to_agent_id))) ORDER BY w.wakeup_id",
                (agent_id,),
            )
        )

    def hold_stop(self, run_id: int, agent_id: str, pointer: str) -> None:
        with write_tx(self.conn) as conn:
            pauses.owe_oracle_wakeup(
                conn, run_id, agent_id, pauses.HELD_STOP_REASON, pointer, utcnow()
            )

    def take_self_wakeups(self, agent_id: str) -> list[dict]:
        with write_tx(self.conn) as conn:
            wake.release_held(conn)
            owed = dict_rows(
                conn.execute(
                    "SELECT w.* FROM wakeups w JOIN agents a ON a.agent_id = w.to_agent_id "
                    "LEFT JOIN runs r ON r.run_id = a.run_id "
                    "WHERE w.to_agent_id = ? AND w.sent_at IS NULL "
                    "AND w.hold != 1 "
                    "AND (w.from_agent_id = w.to_agent_id OR w.hold = 2 OR w.created_at <= "
                    f"strftime('%Y-%m-%dT%H:%M:%fZ','now','-{RECIPIENT_TAKES_AFTER_S} seconds')) "
                    # A working reader reads its inbox before it stops, which settles these.
                    # The Oracle's state stays working between its turns.
                    "AND (w.hold = 0 OR a.state != 'working' OR a.role = 'oracle' "
                    "OR w.created_at <= "
                    f"strftime('%Y-%m-%dT%H:%M:%fZ','now','-{wake.HOLD_MAX_MINUTES} minutes')) "
                    # A paused run holds every turn but the Oracle's own wake-ups, such as
                    # a user's directive.
                    "AND (r.state IS NOT 'paused' OR (a.role = 'oracle' "
                    "AND w.from_agent_id = w.to_agent_id)) "
                    "ORDER BY w.wakeup_id",
                    (agent_id,),
                )
            )
            if owed:
                ids = [w["wakeup_id"] for w in owed]
                # The reader wakes now, so what is still held for it goes in the same prompt.
                held = dict_rows(
                    conn.execute(
                        "SELECT * FROM wakeups WHERE to_agent_id = ? AND hold > 0 "
                        f"AND sent_at IS NULL AND wakeup_id NOT IN ({in_clause(ids)})",
                        (agent_id, *ids),
                    )
                )
                owed = sorted(owed + held, key=lambda w: w["wakeup_id"])
                ids = [w["wakeup_id"] for w in owed]
                conn.execute(
                    f"UPDATE wakeups SET sent_at = {NOW} WHERE wakeup_id IN ({in_clause(ids)})",
                    ids,
                )
        for sender in {w["from_agent_id"] for w in owed if w["from_agent_id"] != agent_id}:
            self.release_closed_driver(sender)
        return owed

    def polls_self_wakeups(self, agent_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM agents a JOIN runs r ON r.run_id = a.run_id "
            "WHERE a.agent_id = ? AND a.ended_at IS NULL AND r.state IN ('active', 'paused')",
            (agent_id,),
        ).fetchone()
        return row is not None

    def running_test_runs(self, agent_id: str) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM test_runs WHERE agent_id = ? AND state = 'running'",
            (agent_id,),
        ).fetchone()["n"]

    def wakeups_sent(self, agent_id: str, to_session_name: str) -> int:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                f"UPDATE wakeups SET sent_at = {NOW}, paid_by_send = 1 WHERE from_agent_id = ? "
                "AND to_session_name = ? AND sent_at IS NULL",
                (agent_id, to_session_name),
            )
        if cur.rowcount:
            self.release_closed_driver(agent_id)
        return cur.rowcount

    def wakeups_paid(self, agent_id: str, wakeup_ids: list[int]) -> int:
        if not wakeup_ids:
            return 0
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                f"UPDATE wakeups SET sent_at = {NOW}, paid_by_send = 1 WHERE from_agent_id = ? "
                f"AND sent_at IS NULL AND wakeup_id IN ({in_clause(wakeup_ids)})",
                (agent_id, *wakeup_ids),
            )
        if cur.rowcount:
            self.release_closed_driver(agent_id)
        return cur.rowcount

    def claim_file(
        self,
        caller: str,
        agent_id: str,
        path: str,
        test_path: str | None,
        for_name: str,
        depends_on: list[int] | None = None,
        module_id: int | None = None,
        product_of: int | None = None,
        moved_from: list[str] | None = None,
        no_test_reason: str | None = None,
    ) -> dict:
        depends_on = depends_on or []
        if test_path is not None and test_path.strip().lower() in ("", "none", "null"):
            test_path = None
        if no_test_reason is not None:
            if test_path is not None:
                raise LedgerError(
                    "no_test_reason says the file has no test file, so it cannot come with a "
                    "test_path; leave one out"
                )
            no_test_reason = no_test_reason.strip()
            if not no_test_reason:
                raise LedgerError(
                    "no_test_reason needs a non-empty reason, or leave it out: why the file has "
                    "no behaviour to test"
                )
        path = repo_path(self.repo_root, path)
        if test_path is not None:
            test_path = repo_path(self.repo_root, test_path)
        replaced = [repo_path(self.repo_root, p) for p in moved_from or [] if p.strip()]
        if replaced and product_of is not None:
            raise LedgerError("a product replaces no file; leave moved_from out")
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "lead", "manager")
            target_module = self._claim_module(conn, c, module_id)
            module = conn.execute(
                "SELECT m.name, p.ordinal FROM modules m JOIN phases p ON p.phase_id = m.phase_id "
                "WHERE m.module_id = ?",
                (target_module,),
            ).fetchone()
            if module is not None:
                require_coder_name(for_name, module["ordinal"], module["name"])
            source = (
                self._claim_source(conn, target_module, product_of, for_name, test_path)
                if product_of is not None
                else None
            )
            outside = [
                dep_id
                for dep_id in depends_on
                if conn.execute(
                    "SELECT 1 FROM files WHERE file_id = ? AND module_id = ? "
                    "AND state != 'superseded'",
                    (dep_id, target_module),
                ).fetchone()
                is None
            ]
            if outside:
                raise LedgerError(
                    f"depends_on names file id(s) {outside} that are not claimed files of your "
                    "module; claim each helper first and pass the file_id claim_file returned"
                )
            if any(
                conn.execute(
                    "SELECT 1 FROM files WHERE file_id = ? AND path = ?", (dep_id, path)
                ).fetchone()
                for dep_id in depends_on
            ):
                raise LedgerError(
                    f"depends_on names an earlier claim of {path!r}, and a file cannot depend "
                    "on itself; drop that id"
                )
            if (
                conn.execute(
                    "SELECT 1 FROM files WHERE path = ? AND released_at IS NULL", (path,)
                ).fetchone()
                is not None
            ):
                raise LedgerError(f"path {path!r} already has a live claim")
            held = conn.execute(
                "SELECT path FROM files WHERE owner_agent_id = ? AND released_at IS NULL "
                "AND source_file_id IS NULL",
                (for_name,),
            ).fetchone()
            if held is not None and source is None:
                raise LedgerError(
                    f"{for_name!r} already holds the live claim on {held['path']!r}; "
                    "one Coder owns one file, so claim this path for a new Coder name, or "
                    "pass product_of when the path is generated from that file"
                )
            self._require_replaceable(conn, replaced, {path, test_path}, None)
            if self._would_cycle(conn, c.run_id, depends_on, path):
                raise LedgerError(
                    f"claiming {path!r} with depends_on {depends_on} would make a file depend on "
                    "itself through a cycle; drop the dependency on a file that depends on it"
                )

            cur = conn.execute(
                "INSERT INTO files (module_id, path, test_path, no_test_reason, owner_agent_id, "
                f"state, claimed_at, source_file_id) VALUES (?, ?, ?, ?, ?, ?, {NOW}, ?)",
                (
                    target_module,
                    path,
                    test_path,
                    no_test_reason,
                    for_name,
                    source["state"] if source is not None else "claimed",
                    product_of,
                ),
            )
            file_id = cur.lastrowid
            conn.execute(
                "UPDATE files SET state = 'superseded' WHERE path = ? AND file_id != ? "
                "AND released_at IS NOT NULL AND module_id IN (SELECT m.module_id FROM modules m "
                "JOIN phases p ON p.phase_id = m.phase_id WHERE p.run_id = ?)",
                (path, file_id, c.run_id),
            )
            self._carry_crs_to_file(conn, c.run_id, path, file_id)
            self._carry_claim_links(conn, c.run_id, path, file_id, for_name, target_module)
            conn.executemany(
                "INSERT OR IGNORE INTO file_deps (file_id, depends_on_file_id) VALUES (?, ?)",
                [(file_id, dep_id) for dep_id in depends_on],
            )
            conn.executemany(
                "INSERT OR IGNORE INTO file_moves (file_id, path) VALUES (?, ?)",
                [(file_id, old) for old in replaced],
            )

        claimed = row_dict(self.conn, "files", "file_id", file_id)
        claimed["depends_on"] = list(depends_on)
        if replaced:
            claimed["moved_from"] = replaced
        return claimed

    def _would_cycle(
        self, conn: sqlite3.Connection, run_id: int | None, depends_on: list[int], path: str
    ) -> bool:
        # A new claim on this path takes over the unsettled dependents of the files it replaces
        # (see _carry_claim_links), so a cycle forms when one of those dependents is already
        # reachable from the new claim's dependencies.
        dependents = {
            row["file_id"]
            for row in conn.execute(
                "SELECT DISTINCT f.* FROM file_deps d JOIN files f ON f.file_id = d.file_id "
                "JOIN files old ON old.file_id = d.depends_on_file_id "
                "JOIN modules m ON m.module_id = old.module_id "
                "JOIN phases p ON p.phase_id = m.phase_id "
                "WHERE old.path = ? AND p.run_id = ?",
                (path, run_id),
            ).fetchall()
            if not settle.file_settled(conn, self.repo_root, row)
        }
        seen: set[int] = set()
        stack = list(depends_on)
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            if current in dependents:
                return True
            seen.add(current)
            # A superseded claim, or one this claim supersedes, passes no dependency on.
            stack.extend(
                row["depends_on_file_id"]
                for row in conn.execute(
                    "SELECT d.depends_on_file_id FROM file_deps d "
                    "JOIN files f ON f.file_id = d.file_id "
                    "WHERE d.file_id = ? AND f.state != 'superseded' AND f.path != ?",
                    (current, path),
                )
            )
        return False

    def _carry_claim_links(
        self,
        conn: sqlite3.Connection,
        run_id: int | None,
        path: str,
        file_id: int | None,
        owner: str,
        module_id: int | None,
    ) -> None:
        old_ids = [
            row["file_id"]
            for row in conn.execute(
                "SELECT f.file_id FROM files f JOIN modules m ON m.module_id = f.module_id "
                "JOIN phases p ON p.phase_id = m.phase_id WHERE f.path = ? AND f.file_id != ? "
                "AND f.state = 'superseded' AND p.run_id = ?",
                (path, file_id, run_id),
            )
        ]
        if not old_ids:
            return
        marks = in_clause(old_ids)
        conn.execute(
            "UPDATE briefs SET file_id = ?, module_id = ? WHERE child_role = 'coder' "
            f"AND child_name = ? AND acked_at IS NULL AND voided_at IS NULL "
            f"AND run_id IS ? AND file_id IN ({marks})",
            (file_id, module_id, owner, run_id, *old_ids),
        )
        dependents = conn.execute(
            "SELECT DISTINCT f.* FROM file_deps d JOIN files f ON f.file_id = d.file_id "
            f"WHERE d.depends_on_file_id IN ({marks})",
            old_ids,
        ).fetchall()
        for dependent in dependents:
            if settle.file_settled(conn, self.repo_root, dependent):
                continue
            conn.execute(
                "UPDATE OR IGNORE file_deps SET depends_on_file_id = ? WHERE file_id = ? "
                f"AND depends_on_file_id IN ({marks})",
                (file_id, dependent["file_id"], *old_ids),
            )
            conn.execute(
                f"DELETE FROM file_deps WHERE file_id = ? AND depends_on_file_id IN ({marks})",
                (dependent["file_id"], *old_ids),
            )

    @staticmethod
    def _require_replaceable(
        conn: sqlite3.Connection,
        paths: list[str],
        new_paths: set[str | None],
        own_file_id: int | None,
    ) -> None:
        for old in paths:
            if old in new_paths:
                raise LedgerError(f"{old!r} is a path of the new claim, so it replaces nothing")
            holder = conn.execute(
                "SELECT file_id FROM files WHERE (path = ? OR test_path = ?) "
                "AND released_at IS NULL AND file_id IS NOT ?",
                (old, old, own_file_id),
            ).fetchone()
            if holder is not None:
                raise LedgerError(
                    f"{old!r} still has a live claim; a file a move replaces is one no claim "
                    "holds. Release that claim first"
                )

    def file_move(
        self,
        caller: str,
        agent_id: str,
        path: str,
        new_path: str,
        test_path: str | None = None,
    ) -> dict:
        path, new_path = _slashed(path), repo_path(self.repo_root, new_path)
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "lead")
            row = conn.execute(
                "SELECT * FROM files WHERE path = ? AND released_at IS NULL "
                "AND source_file_id IS NULL",
                (path,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"no live claim for {path!r}")
            if c.module_id != row["module_id"]:
                raise LedgerError(f"{caller!r} is not the Lead of the module that holds {path!r}")
            if row["state"] == "handed_up":
                raise LedgerError(
                    f"{path!r} is handed up. Move it after return_work sends it back, or approve "
                    "the handoff and claim the new path"
                )
            new_test = repo_path(self.repo_root, test_path) if test_path else row["test_path"]
            if (new_path, new_test) == (row["path"], row["test_path"]):
                raise LedgerError(
                    f"{new_path!r} is already the claim's path and its test_path does not change; "
                    "nothing to move"
                )
            for target in {new_path, new_test} - {row["path"], row["test_path"], None}:
                taken = conn.execute(
                    "SELECT 1 FROM files WHERE (path = ? OR test_path = ?) AND released_at IS NULL",
                    (target, target),
                ).fetchone()
                if taken is not None:
                    raise LedgerError(f"path {target!r} already has a live claim")
            replaced = [
                p for p in (row["path"], row["test_path"]) if p and p not in (new_path, new_test)
            ]
            conn.execute(
                "UPDATE files SET path = ?, test_path = ? WHERE file_id = ?",
                (new_path, new_test, row["file_id"]),
            )
            conn.execute(
                "DELETE FROM file_moves WHERE file_id = ? AND path IN (?, ?)",
                (row["file_id"], new_path, new_test),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO file_moves (file_id, path) VALUES (?, ?)",
                [(row["file_id"], old) for old in replaced],
            )

        moved = row_dict(self.conn, "files", "file_id", row["file_id"])
        moved["moved_from"] = replaced
        moved["next"] = (
            f"Tell {row['owner_agent_id']} with message_post(to_name=..., type='change', "
            "body=...) that its file "
            f"is now {new_path} and its test file {new_test}: it writes them there, deletes "
            f"{', '.join(replaced)} with file_delete, and re-anchors the graph nodes of the old "
            "paths with graph_upsert. A Coder that has no brief yet reads the new paths from "
            "its brief, so put them there."
        )
        return moved

    @staticmethod
    def _claim_module(conn: sqlite3.Connection, c: Caller, module_id: int | None) -> int | None:
        if c.role == "lead":
            if module_id is not None and module_id != c.module_id:
                raise LedgerError("a Lead claims files only in its own module")
            return c.module_id
        if module_id is None:
            raise LedgerError("a Manager's claim_file names the module_id of one of its modules")
        row = conn.execute(
            "SELECT 1 FROM modules WHERE module_id = ? AND phase_id = ?", (module_id, c.phase_id)
        ).fetchone()
        if row is None:
            raise LedgerError(f"module {module_id!r} is not a module of {c.name!r}'s phase")
        return module_id

    @staticmethod
    def _claim_source(
        conn: sqlite3.Connection,
        module_id: int | None,
        product_of: int,
        for_name: str,
        test_path: str | None,
    ) -> sqlite3.Row:
        source = conn.execute(
            "SELECT * FROM files WHERE file_id = ? AND module_id = ? AND released_at IS NULL "
            "AND source_file_id IS NULL",
            (product_of, module_id),
        ).fetchone()
        if source is None:
            raise LedgerError(
                f"product_of {product_of!r} is not a live claim of this module; claim the "
                "source file first"
            )
        if source["owner_agent_id"] != for_name:
            raise LedgerError(
                f"a product belongs to its source's Coder, {source['owner_agent_id']!r}, not "
                f"{for_name!r}"
            )
        if test_path is not None:
            raise LedgerError("a product has no test_path; its source's tests cover it")
        return source

    def release_file(self, caller: str, agent_id: str, path: str) -> dict:
        dropped: str | None = None
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "lead")
            row = conn.execute(
                "SELECT * FROM files WHERE path = ? AND released_at IS NULL", (path,)
            ).fetchone()
            if row is None:
                raise LedgerError(f"no live claim for {path!r}")
            if c.module_id != row["module_id"]:
                raise LedgerError(f"{caller!r} is not the Lead of the module that holds {path!r}")
            owner = conn.execute(
                "SELECT name, state FROM agents WHERE name = ? AND ended_at IS NULL",
                (row["owner_agent_id"],),
            ).fetchone()
            if owner is not None and row["source_file_id"] is None:
                raise LedgerError(
                    f"{owner['name']!r} is live ({owner['state']}) and holds this claim; release "
                    "the Coder with agent_release first, or let its handoff close the claim"
                )
            conn.execute(
                f"UPDATE files SET released_at = {NOW}, state = 'released' "
                "WHERE file_id = ? OR (source_file_id = ? AND released_at IS NULL)",
                (row["file_id"], row["file_id"]),
            )
            file_id = row["file_id"]
            queued = conn.execute(
                "SELECT * FROM spawn_queue WHERE child_name = ? AND state = 'queued'",
                (row["owner_agent_id"],),
            ).fetchone()
            if queued is not None and row["source_file_id"] is None:
                dropped = queued["child_name"]
                conn.execute(
                    "UPDATE spawn_queue SET state = 'dropped', reason = ? WHERE queue_id = ?",
                    (f"release_file released its claim on {path}", queued["queue_id"]),
                )

        released = row_dict(self.conn, "files", "file_id", file_id)
        if dropped is not None:
            released["dropped_spawn"] = dropped
        return released

    def who_owns(self, path: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM files WHERE path = ? AND released_at IS NULL", (path,)
        ).fetchone()
        if row is None:
            return {"path": path, "owner": None}
        return {"path": path, "owner": row["owner_agent_id"], "file": dict(row)}

    def override_grant(
        self,
        caller: str,
        agent_id: str,
        rule: str,
        target_agent_name: str,
        target: str,
        reason: str,
    ) -> dict:
        with write_tx(self.conn) as conn:
            c = resolve(conn, caller, agent_id)
            require_role(c, "oracle")
            is_oracle_name = conn.execute(
                "SELECT 1 FROM agents WHERE run_id = ? AND role = 'oracle' AND name = ?",
                (c.run_id, target_agent_name),
            ).fetchone()
            if is_oracle_name is not None:
                raise LedgerError("the Oracle must not grant itself an override")
            cur = conn.execute(
                "INSERT INTO overrides (run_id, rule, target_agent_name, target, reason) "
                "VALUES (?, ?, ?, ?, ?)",
                (c.run_id, rule, target_agent_name, target, reason),
            )
            override_id = cur.lastrowid

        return row_dict(self.conn, "overrides", "override_id", override_id)

    def override_consume(self, run_id: int | None, rule: str, agent_name: str, target: str) -> bool:
        if run_id is None:
            return False
        with write_tx(self.conn) as conn:
            row = conn.execute(
                "SELECT override_id FROM overrides WHERE run_id = ? AND rule = ? "
                "AND target_agent_name = ? AND target = ? AND used_at IS NULL "
                "ORDER BY created_at ASC LIMIT 1",
                (run_id, rule, agent_name, target),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                f"UPDATE overrides SET used_at = {NOW} WHERE override_id = ?",
                (row["override_id"],),
            )

        return True

    def mark_stale(self, agent_id: str, path: str) -> dict:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                f"UPDATE files SET stale_since = {NOW} WHERE released_at IS NULL "
                "AND file_id = (SELECT file_id FROM agents WHERE agent_id = ?) "
                "AND (path = ? OR test_path = ? OR EXISTS (SELECT 1 FROM files p "
                "WHERE p.source_file_id = files.file_id AND p.path = ? "
                "AND p.released_at IS NULL) OR EXISTS (SELECT 1 FROM file_moves m "
                "WHERE m.file_id = files.file_id AND m.path = ?))",
                (agent_id, path, path, path, path),
            )
        return {"path": path, "updated": cur.rowcount > 0}

    def graph_gap(
        self,
        agent_id: str,
        tool: str,
        pattern: str | None,
        path: str | None,
        results: list[str],
    ) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                "INSERT INTO graph_gaps (run_id, agent_id, tool, pattern, path, results_json) "
                "SELECT run_id, agent_id, ?, ?, ?, ? FROM agents "
                "WHERE agent_id = ? AND run_id IS NOT NULL",
                (tool, pattern, path, json.dumps(results[:20]), agent_id),
            )

    def agent_transcript(self, agent_id: str, transcript_path: str) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE agents SET transcript_path = ? WHERE agent_id = ?",
                (transcript_path, agent_id),
            )

    def agent_idle(self, agent_id: str, reason: str) -> bool:
        return self._agent_transition(agent_id, "working", "idle", reason)

    def agent_active(self, agent_id: str, reason: str) -> bool:
        return self._agent_transition(agent_id, "idle", "working", reason)

    def unpark(self, agent_id: str, reason: str) -> bool:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                f"UPDATE agents SET {UNPARK_SET} WHERE agent_id = ? AND state = 'parked' "
                "AND ended_at IS NULL",
                (agent_id,),
            )
            if cur.rowcount:
                self._log_event(conn, agent_id, "parked", "unparked", reason)
        return bool(cur.rowcount)

    def _agent_transition(self, agent_id: str, from_state: str, to_state: str, reason: str) -> bool:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "UPDATE agents SET state = ? WHERE agent_id = ? AND state = ? AND ended_at IS NULL",
                (to_state, agent_id, from_state),
            )
            if cur.rowcount == 0:
                cur = conn.execute(
                    "UPDATE agents SET state_before_park = ? WHERE agent_id = ? "
                    "AND state = 'parked' AND state_before_park = ? AND ended_at IS NULL",
                    (to_state, agent_id, from_state),
                )
            if cur.rowcount == 0:
                return False
            self._log_event(conn, agent_id, from_state, to_state, reason)
        return True

    def agent_compacted(self, agent_id: str, *, planned: bool = False) -> dict:
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE agents SET compact_floor = -1, context_overflow_count = "
                "COALESCE(context_overflow_count, 0) + ? WHERE agent_id = ?",
                (0 if planned else 1, agent_id),
            )
        return self._agent_dict(agent_id)

    def context_regrown(self, agent_id: str, tokens: int, growth: int) -> bool:
        with write_tx(self.conn) as conn:
            floor = conn.execute(
                "SELECT compact_floor FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()["compact_floor"]
            if floor == -1:
                conn.execute(
                    "UPDATE agents SET compact_floor = ? WHERE agent_id = ?", (tokens, agent_id)
                )
                return False
        return floor is None or tokens >= floor + growth

    def events(self, agent_id: str | None = None, limit: int = 200) -> list[dict]:
        if agent_id is not None:
            rows = self.conn.execute(
                "SELECT * FROM agent_events WHERE agent_id = ? ORDER BY event_id DESC LIMIT ?",
                (agent_id, limit),
            )
        else:
            rows = self.conn.execute(
                "SELECT * FROM agent_events ORDER BY event_id DESC LIMIT ?", (limit,)
            )
        return dict_rows(rows)
