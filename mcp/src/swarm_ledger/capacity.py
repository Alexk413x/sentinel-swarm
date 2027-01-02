from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta

from . import lock, memory, permission, procs, rekey, sessions, transcript, wake
from .clock import parse_stamp, stamp
from .db import NOW, dict_rows, in_clause, write_tx
from .host import LedgerHost
from .identity import LedgerError, ResumeDeferred, SpawnDeferred
from .queries import PARK_SET, UNPARK_SET, unread_count

CHILD_ROLES = ("manager", "lead", "coder", "driver")
_PARENT_ROLES = ("manager", "lead")
_MEMBER_ROLES = ("manager", "lead", "coder")
_LIVE_CHILD_STATES = ("registered", "working")
WAITING_FOR_MEMORY = "waiting for memory to resume it for a wake-up"
# A resumed session that is gone sooner than this failed; one that runs this long settled.
RESUME_SETTLE = timedelta(minutes=3)
QUEUED_POINTER = (
    "The ledger starts it once a session slot and free memory allow, oldest first; do not "
    "call agent_spawn for it again"
)
PARK_PRESSURE = "the ledger stopped it under memory pressure while its children work"


class CapacityMixin(LedgerHost):
    def _headroom(self) -> int | None:
        return self.settings.memory.headroom_mb

    def _reserve(self, role: str) -> str | None:
        need = memory.estimate_mb(self.conn, role)
        headroom = self._headroom()
        with lock.admission():
            free = memory.free_mb()
            pending = lock.reserved_mb()
            if free is not None and headroom is not None:
                if free - pending - need < headroom:
                    return (
                        f"{free} MB free, less {pending} MB for sessions still starting on this "
                        f"machine, minus the {role} estimate of {need} MB is below the "
                        f"{headroom} MB headroom"
                    )
            lock.reserve(self.server_pid, self.repo_root, need)
        return None

    def _queued(self, conn: sqlite3.Connection, run_id: int | None) -> list[dict]:
        return dict_rows(
            conn.execute(
                "SELECT * FROM spawn_queue WHERE run_id = ? AND state = 'queued' ORDER BY queue_id",
                (run_id,),
            )
        )

    def _queued_entry(self, child_name: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM spawn_queue WHERE child_name = ? AND state = 'queued'", (child_name,)
        ).fetchone()
        return dict(row) if row is not None else None

    def _queue_reason(self, brief: sqlite3.Row) -> str | None:
        ahead = len(self._queued(self.conn, brief["run_id"]))
        if ahead:
            return f"{ahead} earlier spawn(s) wait in the queue"
        return self._reserve(brief["child_role"])

    def _queue_spawn(self, brief: sqlite3.Row, parent_id: str, reason: str) -> dict:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "INSERT INTO spawn_queue (run_id, brief_id, child_name, role, parent_agent_id, "
                "reason) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    brief["run_id"],
                    brief["brief_id"],
                    brief["child_name"],
                    brief["child_role"],
                    parent_id,
                    reason,
                ),
            )
            queue_id = cur.lastrowid
        return self._queued_result(
            dict(
                self.conn.execute(
                    "SELECT * FROM spawn_queue WHERE queue_id = ?", (queue_id,)
                ).fetchone()
            )
        )

    def _queued_result(self, entry: dict) -> dict:
        return {
            "queued": True,
            "queue_id": entry["queue_id"],
            "child_name": entry["child_name"],
            "role": entry["role"],
            "queued_at": entry["queued_at"],
            "reason": entry["reason"],
            "next": (
                f"{entry['child_name']} is not started yet: the ledger queued it because "
                f"{entry['reason']}. {QUEUED_POINTER}."
            ),
        }

    def start_queued_spawns(self, listing: list[dict]) -> list[dict]:
        started: list[dict] = []
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        if run is None:
            return started
        for entry in self._queued(self.conn, run["run_id"]):
            brief = self.conn.execute(
                "SELECT * FROM briefs WHERE brief_id = ?", (entry["brief_id"],)
            ).fetchone()
            parent = self.conn.execute(
                "SELECT ended_at FROM agents WHERE agent_id = ?", (entry["parent_agent_id"],)
            ).fetchone()
            if (
                brief is None
                or brief["acked_at"] is not None
                or brief["voided_at"] is not None
                or parent is None
            ):
                self._drop_queued(entry, "its brief or its parent is gone")
                continue
            if parent["ended_at"] is not None:
                self._drop_queued(entry, "its parent has ended")
                continue
            try:
                self._require_spawnable(brief, entry["child_name"])
            except SpawnDeferred:
                continue
            except LedgerError as exc:
                self._drop_queued(entry, str(exc))
                continue
            try:
                self._require_spawn_slot(brief)
            except SpawnDeferred as exc:
                self._set_queue_reason(entry, str(exc))
                continue
            short = self._reserve(entry["role"])
            if short is not None:
                self._set_queue_reason(entry, short)
                break
            try:
                spawned = self._start_child(
                    brief,
                    entry["parent_agent_id"],
                    self.session_name(entry["run_id"], entry["child_name"]),
                )
            except sessions.ConfigParseError:
                break
            except LedgerError as exc:
                self._drop_queued(entry, f"the start failed: {exc}")
                continue
            with write_tx(self.conn) as conn:
                conn.execute(
                    f"UPDATE spawn_queue SET state = 'started', started_at = {NOW}, "
                    "agent_id = ? WHERE queue_id = ?",
                    (spawned["agent_id"], entry["queue_id"]),
                )
            started.append(spawned)
        return started

    def orphaned_sessions(self, listing: list[dict]) -> dict[str, tuple[str, str]]:
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        if run is None:
            return {}
        rows = dict_rows(
            self.conn.execute(
                "SELECT agent_id, name, bg_id, ended_at, prior_session_ids FROM agents "
                "WHERE run_id = ?",
                (run["run_id"],),
            )
        )
        live_ids = {r["agent_id"] for r in rows if r["ended_at"] is None}
        live_bg = {r["bg_id"] for r in rows if r["ended_at"] is None and r["bg_id"]}
        owners: dict[str, tuple[str, str]] = {}
        for row in rows:
            for session_id in rekey.prior_ids(row["prior_session_ids"]):
                owners.setdefault(
                    session_id, (row["agent_id"], f"an earlier session of {row['name']}")
                )
            if row["ended_at"] is not None:
                owners.setdefault(row["agent_id"], (row["agent_id"], f"{row['name']} is released"))
        found: dict[str, tuple[str, str]] = {}
        for entry in listing:
            session_id = str(entry.get("sessionId") or "")
            if session_id in live_ids or entry.get("id") in live_bg or session_id not in owners:
                continue
            if sessions.stoppable(entry):
                found[str(entry["id"])] = owners[session_id]
        return found

    def stop_orphaned_sessions(
        self, found: Mapping[str, tuple[str, str]]
    ) -> tuple[list[str], list[str]]:
        stopped: list[str] = []
        failed: list[str] = []
        for bg_id, (agent_id, why) in found.items():
            try:
                sessions.stop(bg_id)
            except LedgerError as exc:
                failed.append(f"session {bg_id} ({why}): {exc}")
                continue
            stopped.append(bg_id)
            with write_tx(self.conn) as conn:
                self._log_event(
                    conn, agent_id, None, "orphan_stopped", f"stopped session {bg_id}: {why}"
                )
        return stopped, failed

    def _set_queue_reason(self, entry: dict, reason: str) -> None:
        if entry["reason"] == reason:
            return
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE spawn_queue SET reason = ? WHERE queue_id = ? AND state = 'queued'",
                (reason, entry["queue_id"]),
            )

    def _drop_queued(self, entry: dict, reason: str) -> None:
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE spawn_queue SET state = 'dropped', reason = ? WHERE queue_id = ?",
                (reason, entry["queue_id"]),
            )
            parent = conn.execute(
                "SELECT name FROM agents WHERE agent_id = ? AND ended_at IS NULL",
                (entry["parent_agent_id"],),
            ).fetchone()
            if parent is not None:
                conn.execute(
                    "INSERT INTO messages (run_id, from_name, to_name, body) "
                    "VALUES (?, 'ledger', ?, ?)",
                    (
                        entry["run_id"],
                        parent["name"],
                        f"The queued spawn of {entry['child_name']} was dropped: {reason}.",
                    ),
                )

    def capacity(self, run_id: int) -> dict:
        free = memory.free_mb()
        reserved = lock.reserved_mb()
        estimates = memory.estimates(self.conn, CHILD_ROLES)
        headroom = self._headroom()
        slots: dict[str, int | None] = {}
        queued = self._queued(self.conn, run_id)
        cap = self.settings.parallelism_cap
        live = self.conn.execute(
            "SELECT COUNT(*) AS n FROM agents WHERE run_id = ? AND ended_at IS NULL", (run_id,)
        ).fetchone()["n"]
        for role, need in estimates.items():
            fit: int | None = None
            if free is not None and headroom is not None:
                fit = max(0, (free - reserved - headroom) // need) if need > 0 else None
            free_cap = None if cap is None else max(0, cap - live)
            limits = [n for n in (fit, free_cap) if n is not None]
            role_cap = self.settings.role_parallelism_cap.get(role)
            if role_cap is not None:
                live_role = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM agents WHERE run_id = ? AND role = ? "
                    "AND ended_at IS NULL",
                    (run_id, role),
                ).fetchone()["n"]
                limits.append(max(0, role_cap - live_role))
            slots[role] = max(0, min(limits) - len(queued)) if limits else None
        parked = self.conn.execute(
            "SELECT name, park_reason FROM agents WHERE run_id = ? AND ended_at IS NULL "
            "AND parked_at IS NOT NULL ORDER BY parked_at",
            (run_id,),
        ).fetchall()
        return {
            "free_mb": free,
            "reserved_mb": reserved,
            "other_swarms": lock.live_swarms(self.server_pid),
            "headroom_mb": headroom,
            "estimate_mb": estimates,
            "spawn_slots": slots,
            "queued_spawns": [
                {"child_name": q["child_name"], "role": q["role"], "queued_at": q["queued_at"]}
                for q in queued
            ],
            "parked": [{"name": p["name"], "reason": p["park_reason"]} for p in parked],
        }

    def sample_memory(self, listing: list[dict]) -> None:
        pids = memory.session_pids()
        rows = self.conn.execute(
            "SELECT agent_id, role, session_pid FROM agents WHERE ended_at IS NULL "
            "AND parked_at IS NULL"
        ).fetchall()
        by_session = {str(e.get("sessionId")): e for e in listing if e.get("sessionId")}
        samples: list[tuple[str, int]] = []
        seen: list[tuple[str, int, int | None]] = []
        for row in rows:
            entry = by_session.get(row["agent_id"])
            if entry is None or not sessions.is_running(entry):
                continue
            pid = entry.get("pid") or pids.get(row["agent_id"])
            if not isinstance(pid, int) or pid <= 0:
                continue
            if pid != row["session_pid"]:
                seen.append((row["agent_id"], pid, procs.created_of(pid)))
            rss = memory.process_rss_mb(pid)
            if rss is not None and rss > 0:
                samples.append((row["role"], rss))
        if samples or seen:
            with write_tx(self.conn) as conn:
                for role, rss in samples:
                    memory.record_sample(conn, role, rss)
                for agent_id, pid, created in seen:
                    conn.execute(
                        "UPDATE agents SET session_pid = ?, session_pid_created = ? "
                        "WHERE agent_id = ?",
                        (pid, created, agent_id),
                    )

    def mark_parked(self, listing: list[dict], now: datetime, grace_seconds: float) -> list[dict]:
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        if run is None:
            return []
        by_session = {str(e.get("sessionId")): e for e in listing if e.get("sessionId")}
        agents = dict_rows(
            self.conn.execute(
                "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL "
                f"AND role IN ({in_clause(_MEMBER_ROLES)})",
                (run["run_id"], *_MEMBER_ROLES),
            )
        )
        parked: list[dict] = []
        for agent in agents:
            entry = by_session.get(agent["agent_id"])
            running = sessions.agent_running(entry, agent)
            self._judge_resume(agent, running, now)
            if running:
                if agent["parked_at"] is not None:
                    with write_tx(self.conn) as conn:
                        conn.execute(
                            f"UPDATE agents SET {UNPARK_SET} WHERE agent_id = ?",
                            (agent["agent_id"],),
                        )
                        self._log_event(conn, agent["agent_id"], None, "unparked", "running")
                continue
            if self._resuming(agent):
                continue
            if agent["parked_at"] is not None:
                self.reowe_unreceived(agent["agent_id"])
                continue
            started = parse_stamp(agent["started_at"])
            if started is not None and (now - started).total_seconds() < grace_seconds:
                continue
            reason = memory.retire_reason(agent["bg_id"])
            if reason is not None:
                reason = f"the daemon retired its session: {reason}"
            elif entry is None:
                reason = "its session is not in claude agents --json"
            else:
                reason = f"its session is not running (state {entry.get('state')})"
            self._park(agent["agent_id"], reason, now)
            self.reowe_unreceived(agent["agent_id"])
            parked.append(agent | {"park_reason": reason})
        return parked

    def _judge_resume(self, agent: dict, running: bool, now: datetime) -> None:
        since = parse_stamp(agent["last_resume_at"])
        if since is None or (not running and self._resuming(agent)):
            return
        elapsed = now - since
        if running and elapsed < RESUME_SETTLE:
            return
        with write_tx(self.conn) as conn:
            conn.execute(
                "UPDATE agents SET last_resume_at = NULL, last_resume_detail = NULL "
                "WHERE agent_id = ?",
                (agent["agent_id"],),
            )
            if running:
                self._log_event(conn, agent["agent_id"], None, "resume_stable", "stayed up")
            elif elapsed < RESUME_SETTLE:
                seconds = max(0, int(elapsed.total_seconds()))
                reason = (
                    f"its resumed session was gone {seconds}s after the resume at "
                    f"{agent['last_resume_at']}: {agent['last_resume_detail'] or 'no detail'}"
                )
                retired = memory.retire_reason(agent["bg_id"])
                if retired is not None:
                    reason = f"{reason}; the daemon retired its session: {retired}"
                self._log_event(conn, agent["agent_id"], None, "resume_vanished", reason)

    def _resuming(self, agent: dict) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM agents WHERE agent_id = ? AND resume_started_at >= "
            f"strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-{rekey.RESUME_WINDOW_S} seconds')",
            (agent["agent_id"],),
        ).fetchone()
        return row is not None

    def _park(self, agent_id: str, reason: str, now: datetime | None = None) -> None:
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "UPDATE agents SET parked_at = COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ','now')), "
                f"park_reason = ?, {PARK_SET} WHERE agent_id = ? AND ended_at IS NULL "
                "AND (parked_at IS NULL OR park_reason IS NOT ?)",
                (stamp(now) if now is not None else None, reason, agent_id, reason),
            )
            if cur.rowcount:
                self._log_event(conn, agent_id, None, "parked", reason)

    def reowe_unreceived(self, agent_id: str) -> None:
        # Call it only for a session that is gone. A send that the target ran no hook after
        # may have gone to a session that had already stopped. A sent_at with no send, such
        # as a cancelled wake-up, stays.
        with write_tx(self.conn) as conn:
            cur = conn.execute(
                "UPDATE wakeups SET sent_at = NULL, paid_by_send = 0 "
                "WHERE to_agent_id = ? AND paid_by_send = 1 AND sent_at > "
                "(SELECT COALESCE(last_heartbeat_at, started_at) FROM agents "
                "WHERE agent_id = ?)",
                (agent_id, agent_id),
            )
            if cur.rowcount:
                self._log_event(
                    conn,
                    agent_id,
                    None,
                    "wake_reowed",
                    f"{cur.rowcount} wake-up(s) sent after its last hook, and its session is gone",
                )

    def wake_stopped_targets(self, target_ids: list[str]) -> set[str]:
        if not target_ids:
            return set()
        rows = dict_rows(
            self.conn.execute(
                f"SELECT * FROM agents WHERE agent_id IN ({in_clause(target_ids)}) "
                "AND ended_at IS NULL",
                target_ids,
            )
        )
        try:
            listing = sessions.list_sessions()
        except LedgerError:
            return {r["agent_id"] for r in rows if r["parked_at"] is not None}
        handled: set[str] = set()
        for row in rows:
            entry = sessions.find_session(listing, row["agent_id"])
            if sessions.agent_running(entry, row):
                if row["parked_at"] is not None:
                    # The park is claimed and `claude stop` is on its way: the session is dying,
                    # so the wake-up stays owed and `resume_parked` brings it back.
                    handled.add(row["agent_id"])
                continue
            others = [e for e in listing if e.get("sessionId") != row["agent_id"]]
            moved = sessions.resumed_entry(others, None, row["session_name"])
            if moved is not None:
                self.adopt_resumed(row["agent_id"], str(moved["sessionId"]))
                continue
            handled.add(row["agent_id"])
            if row["role"] == "oracle" or not row["session_name"] or self._resuming(row):
                continue
            if sessions.resume_source(row) is None:
                continue
            try:
                self.resume_agent(self._row(row["agent_id"]), "the ledger resumed it for a wake-up")
            except ResumeDeferred:
                self._park(row["agent_id"], WAITING_FOR_MEMORY)
            except LedgerError:
                pass
        return handled

    def _row(self, agent_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()

    def resume_parked(self) -> list[dict]:
        with write_tx(self.conn) as conn:
            wake.release_held(conn)
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        if run is None:
            return []
        candidates = dict_rows(
            self.conn.execute(
                "SELECT a.*, MIN(w.created_at) AS owed_since, "
                "(SELECT MIN(p.ordinal) FROM phases p WHERE p.phase_id = a.phase_id) AS ordinal, "
                "(SELECT COUNT(*) FROM agents c WHERE c.parent_agent_id = a.agent_id "
                "AND c.ended_at IS NULL AND c.state IN ('registered', 'working')) AS busy "
                "FROM agents a JOIN wakeups w ON w.to_agent_id = a.agent_id "
                "WHERE a.run_id = ? AND a.ended_at IS NULL AND a.parked_at IS NOT NULL "
                "AND a.role != 'oracle' AND a.session_name IS NOT NULL AND w.sent_at IS NULL "
                "AND w.hold != 1 GROUP BY a.agent_id",
                (run["run_id"],),
            )
        )
        candidates.sort(key=lambda a: (a["busy"] > 0, a["ordinal"] or 0, a["owed_since"] or ""))
        resumed: list[dict] = []
        for agent in candidates:
            if self._resuming(agent) or sessions.resume_source(agent) is None:
                continue
            try:
                result = self.resume_agent(
                    self._row(agent["agent_id"]), "the ledger resumed it when memory freed"
                )
            except ResumeDeferred:
                self._park(agent["agent_id"], WAITING_FOR_MEMORY)
                break
            except LedgerError:
                continue
            resumed.append(result)
        return resumed

    def _shortfall(self, run_id: int) -> tuple[int, list[dict]] | None:
        headroom = self._headroom()
        free = memory.free_mb()
        if headroom is None or free is None:
            return None
        queued = self._queued(self.conn, run_id)
        queued_mb = sum(memory.estimate_mb(self.conn, q["role"]) for q in queued)
        return headroom + queued_mb + lock.reserved_mb() - free, queued

    def park_idle_parents(self, listing: list[dict], freed_mb: int = 0) -> list[dict]:
        if not self.settings.memory.park_idle_parents:
            return []
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        shortfall = None if run is None else self._shortfall(run["run_id"])
        if run is None or shortfall is None:
            return []
        need = shortfall[0] - freed_mb
        if need <= 0:
            return []
        by_session = {str(e.get("sessionId")): e for e in listing if e.get("sessionId")}
        parents = dict_rows(
            self.conn.execute(
                "SELECT a.* FROM agents a WHERE a.run_id = ? AND a.ended_at IS NULL "
                "AND a.parked_at IS NULL AND a.state = 'idle' AND a.bg_id IS NOT NULL "
                f"AND a.role IN ({in_clause(_PARENT_ROLES)}) "
                "AND EXISTS (SELECT 1 FROM agents c WHERE c.parent_agent_id = a.agent_id "
                f"AND c.ended_at IS NULL AND c.state IN ({in_clause(_LIVE_CHILD_STATES)})) "
                "ORDER BY CASE a.role WHEN 'lead' THEN 0 ELSE 1 END, a.last_heartbeat_at",
                (run["run_id"], *_PARENT_ROLES, *_LIVE_CHILD_STATES),
            )
        )
        parked: list[dict] = []
        for parent in parents:
            if need <= 0:
                break
            entry = by_session.get(parent["agent_id"])
            if entry is None or not sessions.is_running(entry):
                continue
            if not self._claim_park(parent):
                continue
            try:
                sessions.stop(parent["bg_id"])
            except LedgerError as exc:
                with write_tx(self.conn) as conn:
                    conn.execute(
                        f"UPDATE agents SET {UNPARK_SET} WHERE agent_id = ?",
                        (parent["agent_id"],),
                    )
                    self._log_event(conn, parent["agent_id"], None, "park_failed", str(exc))
                continue
            parked.append(parent)
            need -= memory.estimate_mb(self.conn, parent["role"])
        return parked

    def _claim_park(self, parent: dict) -> bool:
        with write_tx(self.conn) as conn:
            owed = conn.execute(
                "SELECT 1 FROM wakeups WHERE to_agent_id = ? AND sent_at IS NULL",
                (parent["agent_id"],),
            ).fetchone()
            if owed is not None or unread_count(conn, parent["run_id"], parent["name"]):
                return False
            cur = conn.execute(
                f"UPDATE agents SET parked_at = {NOW}, park_reason = ?, {PARK_SET} "
                "WHERE agent_id = ? AND parked_at IS NULL AND state = 'idle'",
                (PARK_PRESSURE, parent["agent_id"]),
            )
            if cur.rowcount:
                self._log_event(conn, parent["agent_id"], "idle", "parked", PARK_PRESSURE)
            return bool(cur.rowcount)

    def park_blocked_coders(
        self, listing: list[dict], now: datetime, freed_mb: int = 0
    ) -> list[dict]:
        minutes = self.settings.memory.park_blocked_minutes
        if minutes <= 0:
            return []
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        shortfall = None if run is None else self._shortfall(run["run_id"])
        if run is None or shortfall is None:
            return []
        need = shortfall[0] - freed_mb
        if not shortfall[1] or need <= 0:
            return []
        cutoff = now - timedelta(minutes=minutes)
        held = {r["agent_id"] for r in permission.open_requests(self.conn, run["run_id"], now)}
        by_session = {str(e.get("sessionId")): e for e in listing if e.get("sessionId")}
        coders = dict_rows(
            self.conn.execute(
                "SELECT * FROM agents WHERE run_id = ? AND ended_at IS NULL "
                "AND parked_at IS NULL AND role = 'coder' AND state IN ('idle', 'working') "
                "AND bg_id IS NOT NULL ORDER BY COALESCE(last_heartbeat_at, started_at)",
                (run["run_id"],),
            )
        )
        parked: list[dict] = []
        for coder in coders:
            if need <= 0:
                break
            last = parse_stamp(coder["last_heartbeat_at"]) or parse_stamp(coder["started_at"])
            if last is None or last > cutoff or coder["agent_id"] in held:
                continue
            entry = by_session.get(coder["agent_id"])
            if not sessions.agent_running(entry, coder) or not _ended_its_turn(entry, coder):
                continue
            if transcript.pending_use(coder["transcript_path"]) is not None:
                continue
            reason = (
                f"the ledger stopped it: idle on a blocker with no activity for over {minutes} "
                "minutes while a spawn waits for memory"
            )
            if not self._claim_blocked_coder(coder, reason):
                continue
            try:
                sessions.stop(coder["bg_id"])
            except LedgerError as exc:
                with write_tx(self.conn) as conn:
                    conn.execute(
                        "UPDATE agents SET state = ?, state_before_park = NULL, parked_at = NULL, "
                        "park_reason = NULL WHERE agent_id = ? AND state = 'parked'",
                        (coder["state"], coder["agent_id"]),
                    )
                    self._log_event(conn, coder["agent_id"], None, "park_failed", str(exc))
                continue
            parked.append(coder | {"park_reason": reason})
            need -= memory.estimate_mb(self.conn, "coder")
        return parked

    def _claim_blocked_coder(self, coder: dict, reason: str) -> bool:
        with write_tx(self.conn) as conn:
            owed = conn.execute(
                "SELECT 1 FROM wakeups WHERE (to_agent_id = ? OR from_agent_id = ?) "
                "AND sent_at IS NULL",
                (coder["agent_id"], coder["agent_id"]),
            ).fetchone()
            testing = conn.execute(
                "SELECT 1 FROM test_runs WHERE agent_id = ? AND state = 'running'",
                (coder["agent_id"],),
            ).fetchone()
            if owed is not None or testing is not None:
                return False
            if unread_count(conn, coder["run_id"], coder["name"]):
                return False
            # A session that ended its turn on a blocker is idle whatever its last state was:
            # `crashed` reports a parked agent whose state before the park is working.
            cur = conn.execute(
                f"UPDATE agents SET parked_at = {NOW}, park_reason = ?, "
                "state_before_park = 'idle', state = 'parked' "
                "WHERE agent_id = ? AND parked_at IS NULL AND state IN ('idle', 'working')",
                (reason, coder["agent_id"]),
            )
            if cur.rowcount:
                self._log_event(conn, coder["agent_id"], coder["state"], "parked", reason)
            return bool(cur.rowcount)

    def release_finished_parked(self, now: datetime) -> list[dict]:
        run = self.conn.execute("SELECT run_id FROM runs WHERE state = 'active'").fetchone()
        if run is None:
            return []
        minutes = self.settings.watchdog.idle_exit_minutes
        cutoff = stamp(now - timedelta(minutes=minutes))
        candidates = dict_rows(
            self.conn.execute(
                "SELECT a.*, p.state AS phase_state, m.state AS module_state, "
                "(SELECT r.outcome FROM reviews r WHERE r.module_id = a.module_id "
                "AND r.kind = 'manager' ORDER BY r.review_id DESC LIMIT 1) AS module_review "
                "FROM agents a LEFT JOIN phases p ON p.phase_id = a.phase_id "
                "LEFT JOIN modules m ON m.module_id = a.module_id "
                "WHERE a.run_id = ? AND a.ended_at IS NULL AND a.state = 'parked' "
                f"AND a.role IN ({in_clause(_PARENT_ROLES)}) AND a.parked_at <= ? "
                "AND NOT EXISTS (SELECT 1 FROM agents c WHERE c.parent_agent_id = a.agent_id "
                "AND c.ended_at IS NULL) "
                "AND NOT EXISTS (SELECT 1 FROM wakeups w WHERE w.to_agent_id = a.agent_id "
                "AND w.sent_at IS NULL) ORDER BY a.parked_at",
                (run["run_id"], *_PARENT_ROLES, cutoff),
            )
        )
        released: list[dict] = []
        for agent in candidates:
            done = _finished_scope(agent)
            if done is None or unread_count(self.conn, agent["run_id"], agent["name"]):
                continue
            reason = (
                f"the watchdog released it: parked over {minutes} minutes "
                f"({agent['park_reason']}), and {done}"
            )
            with self._release_tx() as conn:
                self._release_agent(conn, agent["agent_id"], reason)
            released.append(agent | {"release_reason": reason})
        return released


def _ended_its_turn(entry: dict | None, agent: dict) -> bool:
    states = {str(entry.get(key) or "").lower() for key in ("status", "state")} if entry else set()
    if agent["state"] == "working":
        return bool(states & {"waiting", "blocked"})
    return "busy" not in states


def _finished_scope(agent: dict) -> str | None:
    if agent["role"] == "manager" and agent["phase_state"] in ("handed_up", "approved"):
        return f"its phase is {agent['phase_state']}"
    if agent["role"] == "lead":
        if agent["module_state"] == "approved":
            return "its module is approved"
        if agent["module_review"] == "accepted":
            return "its module_review is accepted"
    return None
