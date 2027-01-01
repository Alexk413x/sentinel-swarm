from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from helpers import make_host, settings_text
from test_rekey import MovingClaude, _dormant, _stops, claude
from test_sessions import (
    Ctx,
    _bootstrap,
    _brief_coder,
    _brief_second_lead,
    _row,
    _spawn_coder,
    host,
)

from swarm_ledger import lock, memory, watchdog
from swarm_ledger.clock import stamp, utcnow
from swarm_ledger.db import write_tx
from swarm_ledger.hooks import events
from swarm_ledger.ledger import Ledger
from swarm_ledger.queries import PARK_SET
from swarm_ledger.settings import Settings, WatchdogSettings, load_settings

__all__ = ["claude", "host"]

VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               10000.
Pages active:                            200000.
Pages inactive:                           50000.
Pages speculative:                         4000.
Pages purgeable:                           2000.
"""


@pytest.fixture
def free(monkeypatch: pytest.MonkeyPatch) -> dict[str, int | None]:
    box: dict[str, int | None] = {"mb": 64_000}
    monkeypatch.setattr(memory, "free_mb", lambda: box["mb"])
    return box


def _reservations_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lock, "RESERVATION_S", 60.0)
    lock._reservations_path().unlink(missing_ok=True)


def _daemon_log(text: str) -> None:
    path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "daemon.log"
    path.write_text(text, encoding="utf-8")


def _owed_rows(ledger: Ledger, to_agent_id: str) -> list[dict]:
    return [
        dict(r)
        for r in ledger.conn.execute(
            "SELECT * FROM wakeups WHERE to_agent_id = ? ORDER BY wakeup_id", (to_agent_id,)
        )
    ]


def _park_manager(ledger: Ledger, claude: MovingClaude, ctx: Ctx) -> None:
    claude.stop_session(ctx.manager[1])
    ledger.agent_idle(ctx.manager[1], "stop")
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET parked_at = strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
            f"park_reason = 'retired', {PARK_SET} WHERE agent_id = ?",
            (ctx.manager[1],),
        )


# -- measuring -----------------------------------------------------------------------------------


def test_vm_stat_counts_free_inactive_speculative_and_purgeable_pages() -> None:
    assert memory.parse_vm_stat(VM_STAT) == (10000 + 50000 + 4000 + 2000) * 16384 // 1024**2


def test_meminfo_reads_mem_available() -> None:
    text = "MemTotal:       32000000 kB\nMemAvailable:    2048000 kB\n"
    assert memory.parse_meminfo(text) == 2000


def test_free_memory_is_sampled_on_this_machine() -> None:
    assert isinstance(memory.platform_free_mb(), int)


def test_the_daemon_logs_last_retire_line_gives_the_reason() -> None:
    _daemon_log(
        "bg retire 1234abcd: settled\n"
        "bg: low memory (685MB free) - retiring settled workers before spawning 99999999\n"
        "bg retire 1234abcd: idle-prompt, idle 6m [low memory]\n"
    )
    assert memory.retire_reason("1234abcd") == "idle-prompt, idle 6m [low memory]"
    assert memory.retire_reason("00000000") is None


def test_a_missing_daemon_log_gives_no_reason() -> None:
    assert memory.retire_reason("1234abcd") is None


def test_role_estimates_start_at_the_defaults_and_follow_samples(ledger: Ledger) -> None:
    assert memory.estimate_mb(ledger.conn, "lead") == memory.SESSION_MB
    assert memory.estimate_mb(ledger.conn, "coder") == memory.SESSION_MB + memory.CODER_CHILDREN_MB
    with write_tx(ledger.conn) as conn:
        memory.record_sample(conn, "lead", 200)
        memory.record_sample(conn, "lead", 400)
        memory.record_sample(conn, "coder", 250)
    assert memory.estimate_mb(ledger.conn, "lead") == 300
    assert memory.estimate_mb(ledger.conn, "coder") == 250 + memory.CODER_CHILDREN_MB


def test_the_watchdog_samples_each_live_sessions_memory(
    ledger: Ledger, claude: MovingClaude, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _bootstrap(ledger, claude)
    monkeypatch.setattr(memory, "process_rss_mb", lambda pid: 500)
    ledger.sample_memory(claude.listing)
    assert memory.estimate_mb(ledger.conn, "manager") == 500
    assert memory.estimate_mb(ledger.conn, "coder") == memory.default_mb("coder")
    assert ctx.run_id


# -- admission -----------------------------------------------------------------------------------


def test_a_spawn_that_would_cross_the_headroom_is_queued_not_started(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = 1_800
    spawns = len([a for a, _ in claude.calls if "--bg" in a])

    queued = ledger.agent_spawn(*ctx.lead, name)

    assert queued["queued"] is True
    assert queued["child_name"] == name
    assert "do not call agent_spawn for it again" in queued["next"]
    assert len([a for a, _ in claude.calls if "--bg" in a]) == spawns
    assert ledger.agent_spawn(*ctx.lead, name)["queue_id"] == queued["queue_id"]
    capacity = ledger.run_status(*ctx.lead)["capacity"]
    assert capacity["queued_spawns"] == [
        {"child_name": name, "role": "coder", "queued_at": queued["queued_at"]}
    ]
    assert capacity["free_mb"] == 1_800
    assert capacity["headroom_mb"] == 1_500
    assert capacity["spawn_slots"]["coder"] == 0


def test_a_spawn_behind_a_queued_one_waits_its_turn(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    first = _brief_coder(ledger, ctx, "c1")
    second = _brief_coder(ledger, ctx, "c2")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, first)
    free["mb"] = 64_000
    assert ledger.agent_spawn(*ctx.lead, second)["queued"] is True


def test_queued_spawns_start_oldest_first_when_memory_frees(
    ledger: Ledger, claude: MovingClaude, free: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _bootstrap(ledger, claude)
    first = _brief_coder(ledger, ctx, "c1")
    second = _brief_coder(ledger, ctx, "c2")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, first)
    ledger.agent_spawn(*ctx.lead, second)

    assert ledger.start_queued_spawns(claude.listing) == []
    free["mb"] = 1_500 + 600 + 100
    _reservations_on(monkeypatch)
    started = ledger.start_queued_spawns(claude.listing)

    assert [s["name"] for s in started] == [first]
    assert _row(ledger, started[0]["agent_id"])["state"] == "registered"
    queue = ledger.conn.execute("SELECT child_name, state FROM spawn_queue ORDER BY queue_id")
    assert [tuple(r) for r in queue] == [(first, "started"), (second, "queued")]


def test_a_spawn_queued_at_the_cap_starts_once_a_release_frees_a_slot(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx = _bootstrap(ledger, claude)
    _brief_second_lead(ledger, ctx)
    other = ledger.agent_spawn(*ctx.manager, "lead-p1-module-2")
    name = _brief_coder(ledger, ctx, "c1")
    ledger.settings.parallelism_cap = 4

    queued = ledger.agent_spawn(*ctx.lead, name)

    assert queued["queued"] is True
    assert "parallelism cap of 4 is reached" in queued["reason"]
    assert ledger.start_queued_spawns(claude.listing) == []
    ledger.agent_release(*ctx.manager, other["agent_id"])
    started = ledger.start_queued_spawns(claude.listing)
    assert [s["name"] for s in started] == [name]
    assert _row(ledger, started[0]["agent_id"])["state"] == "registered"
    assert ledger.conn.execute("SELECT state FROM spawn_queue").fetchone()["state"] == "started"


def test_a_spawn_queued_at_the_cap_names_memory_once_only_memory_holds_it_back(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    ledger.settings.parallelism_cap = 3
    ledger.agent_spawn(*ctx.lead, name)
    ledger.settings.parallelism_cap = None
    free["mb"] = 1_000

    assert ledger.start_queued_spawns(claude.listing) == []

    reason = ledger.conn.execute("SELECT reason FROM spawn_queue").fetchone()["reason"]
    assert "1000 MB free" in reason and "headroom" in reason


def test_a_queued_spawn_whose_parent_ended_is_dropped(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, name)
    ledger.agent_release(*ctx.manager, ctx.lead[1])
    free["mb"] = 64_000
    assert ledger.start_queued_spawns(claude.listing) == []
    state = ledger.conn.execute("SELECT state FROM spawn_queue").fetchone()["state"]
    assert state == "dropped"


def test_a_queued_spawn_refused_for_good_is_dropped_whatever_its_name(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    # The refusal names the child, and this name holds both "cap" and "paused".
    name = _brief_coder(ledger, ctx, "paused-capacity")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, name)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE files SET released_at = '2026-01-01T00:00:00.000Z'")
    free["mb"] = 64_000

    assert ledger.start_queued_spawns(claude.listing) == []

    row = ledger.conn.execute("SELECT state FROM spawn_queue").fetchone()
    assert row["state"] == "dropped"


def test_a_queued_spawn_into_a_paused_phase_stays_queued(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, name)
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE phases SET paused_at = '2026-01-01T00:00:00.000Z', pause_reason = 'a fix'"
        )
    free["mb"] = 64_000

    assert ledger.start_queued_spawns(claude.listing) == []
    assert ledger.conn.execute("SELECT state FROM spawn_queue").fetchone()["state"] == "queued"

    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE phases SET paused_at = NULL, pause_reason = NULL")
    assert [s["name"] for s in ledger.start_queued_spawns(claude.listing)] == [name]


def test_unknown_free_memory_admits_the_spawn(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = None
    assert "queued" not in ledger.agent_spawn(*ctx.lead, name)


def test_the_oracle_does_not_stop_on_work_while_a_spawn_is_queued(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, name)
    for agent_id in (ctx.manager[1], ctx.lead[1]):
        ledger.agent_idle(agent_id, "stop")
    run = dict(ledger.conn.execute("SELECT * FROM runs").fetchone())
    assert events._oracle_work_block(ledger, run, _row(ledger, ctx.oracle[1])) is None
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE spawn_queue SET state = 'dropped'")
    assert events._oracle_work_block(ledger, run, _row(ledger, ctx.oracle[1])) is not None


# -- parking and resuming ------------------------------------------------------------------------


def test_a_live_agent_whose_session_is_gone_is_parked_with_the_daemons_reason(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx = _bootstrap(ledger, claude)
    ledger.agent_idle(ctx.manager[1], "stop")
    bg_id = _row(ledger, ctx.manager[1])["bg_id"]
    claude.listing[:] = [e for e in claude.listing if e["sessionId"] != ctx.manager[1]]
    _daemon_log(f"bg retire {bg_id}: idle-prompt, idle 6m [low memory]\n")

    parked = ledger.mark_parked(claude.listing, utcnow() + timedelta(minutes=5), 120)

    assert [p["name"] for p in parked] == ["mgr-p1-phase-1"]
    row = _row(ledger, ctx.manager[1])
    assert row["park_reason"] == "the daemon retired its session: idle-prompt, idle 6m [low memory]"
    assert row["ended_at"] is None
    assert (row["state"], row["state_before_park"]) == ("parked", "idle")
    assert ledger.run_status(*ctx.oracle)["capacity"]["parked"] == [
        {"name": "mgr-p1-phase-1", "reason": row["park_reason"]}
    ]


def test_a_session_seen_running_again_is_no_longer_parked(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    entry = claude.entry(ctx.manager[1])
    assert entry is not None
    entry["status"] = "idle"
    ledger.mark_parked(claude.listing, utcnow(), 120)
    assert _row(ledger, ctx.manager[1])["parked_at"] is None


def test_a_wake_up_owed_to_a_parked_agent_resumes_it_and_reaches_the_new_session(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    ledger.mod_session(ctx.lead[1])
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")

    answer = events.handle_owed(ledger, {"session_id": ctx.lead[1]})

    assert answer == {"wakeups": []}
    new_id = claude.resumed[0]
    resume = next(a for a, _ in claude.calls if a[0] == "--resume")
    assert "module-1 is done" not in resume[3]
    assert "is waiting in the ledger" in resume[3]
    manager = _row(ledger, new_id)
    assert manager["parked_at"] is None
    assert all(w["sent_at"] for w in _owed_rows(ledger, new_id))
    assert ledger.message_inbox("mgr-p1-phase-1", new_id)["messages"]


def test_a_second_wake_up_while_a_resume_is_in_flight_starts_no_second_copy(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    claude.visible = False
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "one", type="change")
    events.handle_owed(ledger, {"session_id": ctx.lead[1]})
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "two", type="change")
    events.handle_owed(ledger, {"session_id": ctx.lead[1]})
    assert len(claude.resumed) == 1


def test_a_wake_up_owed_to_the_oracle_never_resumes_it(
    ledger: Ledger, claude: MovingClaude
) -> None:
    ctx = _bootstrap(ledger, claude)
    claude.stop_session(ctx.oracle[1])
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "INSERT INTO wakeups (run_id, from_agent_id, to_agent_id, to_name, to_session_name, "
            "reason, pointer) VALUES (?, ?, ?, 'oracle', 'my-host-oracle', 'test', 'x')",
            (ctx.run_id, ctx.manager[1], ctx.oracle[1]),
        )
    events.handle_owed(ledger, {"session_id": ctx.manager[1]})
    assert claude.resumed == []


def test_unknown_liveness_resumes_nothing(ledger: Ledger, claude: MovingClaude) -> None:
    ctx = _bootstrap(ledger, claude)
    claude.stop_session(ctx.manager[1])
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")
    claude.fail["agents"] = "boom"
    answer = events.handle_owed(ledger, {"session_id": ctx.lead[1]})
    assert claude.resumed == []
    assert answer is not None and len(answer["wakeups"]) == 1


def test_a_resume_waits_for_memory_while_other_sessions_of_the_run_run(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    free["mb"] = 1_000
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")

    events.handle_owed(ledger, {"session_id": ctx.lead[1]})

    assert claude.resumed == []
    assert _row(ledger, ctx.manager[1])["park_reason"] == (
        "waiting for memory to resume it for a wake-up"
    )
    free["mb"] = 64_000
    resumed = ledger.resume_parked()
    assert [r["session_id"] for r in resumed] == claude.resumed


def test_a_wake_up_resume_waits_for_memory_even_when_no_session_of_the_run_runs(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    claude.stop_session(ctx.lead[1])
    free["mb"] = 1_000
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")

    events.handle_owed(ledger, {"session_id": ctx.lead[1]})

    assert claude.resumed == []
    assert _row(ledger, ctx.manager[1])["parked_at"] is not None


def test_the_watchdog_resume_waits_for_memory_even_when_no_session_of_the_run_runs(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    claude.stop_session(ctx.lead[1])
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")
    free["mb"] = 1_000

    assert ledger.resume_parked() == []
    assert claude.resumed == []
    free["mb"] = 64_000
    assert [r["session_id"] for r in ledger.resume_parked()] == claude.resumed


def test_agent_resume_leaves_the_agent_parked_while_memory_is_short(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    free["mb"] = 1_000

    answer = ledger.agent_resume(*ctx.lead, "mgr-p1-phase-1")

    assert claude.resumed == []
    assert answer["deferred"] is True
    assert answer["reachable"] is False
    assert "1000 MB free" in answer["reason"]
    assert "retries" in answer["next"]
    row = _row(ledger, ctx.manager[1])
    assert row["parked_at"] is not None and row["resume_started_at"] is None
    owed = [w for w in _owed_rows(ledger, ctx.manager[1]) if w["sent_at"] is None]
    assert len(owed) == 1

    ledger.agent_resume(*ctx.lead, "mgr-p1-phase-1")
    assert len([w for w in _owed_rows(ledger, ctx.manager[1]) if w["sent_at"] is None]) == 1

    free["mb"] = 64_000
    resumed = ledger.resume_parked()
    assert [r["session_id"] for r in resumed] == claude.resumed


def test_parked_agents_resume_parents_of_finished_children_first(
    ledger: Ledger, claude: MovingClaude, free: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _bootstrap(ledger, claude)
    _spawn_coder(ledger, ctx, "c1")
    second = _brief_second_lead(ledger, ctx)
    lead2 = ledger.agent_spawn(*ctx.manager, second)
    ledger.brief_ack(second, lead2["agent_id"])
    for agent_id in (ctx.lead[1], lead2["agent_id"]):
        claude.stop_session(agent_id)
        ledger.agent_idle(agent_id, "stop")
        ledger._park(agent_id, "retired")
    ledger.message_post(
        *ctx.manager, ctx.lead[0], "first, but its Coder still works", type="change"
    )
    ledger.message_post(*ctx.manager, second, "second, with no working child", type="change")
    free["mb"] = 1_500 + 300 + 100
    _reservations_on(monkeypatch)

    resumed = ledger.resume_parked()

    assert [r["agent"]["name"] for r in resumed] == [second]


def test_an_idle_parent_with_working_children_is_parked_under_memory_pressure(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _spawn_coder(ledger, ctx, "c1")
    ledger.agent_idle(ctx.lead[1], "stop")
    free["mb"] = 1_200

    parked = ledger.park_idle_parents(claude.listing)

    assert [p["name"] for p in parked] == [ctx.lead[0]]
    assert claude.commands("stop") == [["stop", _row(ledger, ctx.lead[1])["bg_id"]]]
    assert _row(ledger, ctx.lead[1])["parked_at"] is not None
    assert _row(ledger, coder[1])["parked_at"] is None


def test_a_parent_that_is_owed_a_wake_up_is_not_parked(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _spawn_coder(ledger, ctx, "c1")
    ledger.agent_idle(ctx.lead[1], "stop")
    ledger.message_post(*coder, ctx.lead[0], "a question", type="change")
    free["mb"] = 1_200
    assert ledger.park_idle_parents(claude.listing) == []


def test_parking_is_off_when_the_setting_says_so(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _spawn_coder(ledger, ctx, "c1")
    ledger.agent_idle(ctx.lead[1], "stop")
    ledger.settings.memory.park_idle_parents = False
    free["mb"] = 1_200
    assert ledger.park_idle_parents(claude.listing) == []


def test_no_pressure_parks_nobody(ledger: Ledger, claude: MovingClaude, free: dict) -> None:
    ctx = _bootstrap(ledger, claude)
    _spawn_coder(ledger, ctx, "c1")
    ledger.agent_idle(ctx.lead[1], "stop")
    assert ledger.park_idle_parents(claude.listing) == []


def _blocked_coder(
    ledger: Ledger, claude: MovingClaude, ctx: Ctx, slug: str, silent_minutes: int = 20
) -> tuple[str, str]:
    coder = _spawn_coder(ledger, ctx, slug)
    entry = claude.entry(coder[1])
    assert entry is not None
    entry["status"] = "waiting"
    _silent_for(ledger, coder[1], silent_minutes)
    return coder


def _silent_for(ledger: Ledger, agent_id: str, minutes: int) -> None:
    with write_tx(ledger.conn) as conn:
        conn.execute(
            "UPDATE agents SET last_heartbeat_at = ? WHERE agent_id = ?",
            (stamp(utcnow() - timedelta(minutes=minutes)), agent_id),
        )


def _queue_a_spawn(ledger: Ledger, ctx: Ctx, free: dict, mb: int = 1_000) -> str:
    name = _brief_coder(ledger, ctx, "queued")
    free["mb"] = mb
    assert ledger.agent_spawn(*ctx.lead, name)["queued"] is True
    return name


def test_a_coder_blocked_for_minutes_is_parked_while_a_spawn_waits_for_memory(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _blocked_coder(ledger, claude, ctx, "c1")
    _queue_a_spawn(ledger, ctx, free)

    parked = ledger.park_blocked_coders(claude.listing, utcnow())

    row = _row(ledger, coder[1])
    assert [p["name"] for p in parked] == [coder[0]]
    assert claude.commands("stop") == [["stop", row["bg_id"]]]
    assert row["parked_at"] is not None and row["state"] == "parked"
    assert row["state_before_park"] == "idle"
    assert "blocker" in row["park_reason"] and "10 minutes" in row["park_reason"]
    assert _row(ledger, ctx.lead[1])["parked_at"] is None


def test_an_idle_coder_silent_for_minutes_is_parked_too(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _spawn_coder(ledger, ctx, "c1")
    ledger.agent_idle(coder[1], "stop")
    entry = claude.entry(coder[1])
    assert entry is not None
    entry["status"] = "idle"
    _silent_for(ledger, coder[1], 20)
    _queue_a_spawn(ledger, ctx, free)

    parked = ledger.park_blocked_coders(claude.listing, utcnow())

    assert [p["name"] for p in parked] == [coder[0]]


def test_blocked_coders_stay_while_no_spawn_waits(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _blocked_coder(ledger, claude, ctx, "c1")
    free["mb"] = 1_000
    assert ledger.park_blocked_coders(claude.listing, utcnow()) == []
    assert claude.commands("stop") == []


def test_the_most_idle_coders_are_parked_and_only_as_many_as_the_spawn_needs(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    newer = _blocked_coder(ledger, claude, ctx, "c1", silent_minutes=15)
    oldest = _blocked_coder(ledger, claude, ctx, "c2", silent_minutes=60)
    middle = _blocked_coder(ledger, claude, ctx, "c3", silent_minutes=30)
    _queue_a_spawn(ledger, ctx, free)
    need = memory.estimate_mb(ledger.conn, "coder")
    free["mb"] = 1_500 + need - 1

    parked = ledger.park_blocked_coders(claude.listing, utcnow())

    assert [p["name"] for p in parked] == [oldest[0]]
    free["mb"] = 1_500
    again = ledger.park_blocked_coders(claude.listing, utcnow())
    assert [p["name"] for p in again] == [middle[0]]
    assert _row(ledger, newer[1])["parked_at"] is None


def test_the_memory_freed_by_parked_parents_counts_against_the_shortfall(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _blocked_coder(ledger, claude, ctx, "c1")
    _queue_a_spawn(ledger, ctx, free)
    free["mb"] = 1_500
    covered = memory.estimate_mb(ledger.conn, "coder")
    assert ledger.park_blocked_coders(claude.listing, utcnow(), freed_mb=covered) == []


@pytest.mark.parametrize(
    "hold",
    [
        "recent heartbeat",
        "owed a wake-up",
        "owes a wake-up",
        "unread message",
        "open test run",
        "pending request",
        "held permission",
        "session busy",
        "setting off",
    ],
)
def test_a_coder_that_is_not_idle_on_a_blocker_is_not_parked(
    ledger: Ledger, claude: MovingClaude, free: dict, tmp_path: Path, hold: str
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _blocked_coder(ledger, claude, ctx, "c1")
    if hold == "recent heartbeat":
        _silent_for(ledger, coder[1], 9)
    elif hold == "owed a wake-up":
        ledger.message_post(*ctx.lead, coder[0], "an answer", type="change")
    elif hold == "owes a wake-up":
        ledger.message_post(*coder, ctx.lead[0], "a question", type="change")
    elif hold == "unread message":
        ledger.message_post(*ctx.lead, coder[0], "a note", type="change")
        with write_tx(ledger.conn) as conn:
            conn.execute("DELETE FROM wakeups")
    elif hold == "open test run":
        with write_tx(ledger.conn) as conn:
            conn.execute(
                "INSERT INTO test_runs (run_id, agent_id, scope, state) "
                "VALUES (?, ?, 'file', 'running')",
                (ctx.run_id, coder[1]),
            )
    elif hold == "pending request":
        transcript = tmp_path / "coder.jsonl"
        use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}
        record = {"type": "assistant", "message": {"role": "assistant", "content": [use]}}
        transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with write_tx(ledger.conn) as conn:
            conn.execute(
                "UPDATE agents SET transcript_path = ? WHERE agent_id = ?",
                (str(transcript), coder[1]),
            )
    elif hold == "held permission":
        with write_tx(ledger.conn) as conn:
            conn.execute(
                "INSERT INTO permission_requests (run_id, agent_id, tool, summary, expires_at) "
                "VALUES (?, ?, 'Bash', 'ls', ?)",
                (ctx.run_id, coder[1], stamp(utcnow() + timedelta(minutes=5))),
            )
    elif hold == "session busy":
        entry = claude.entry(coder[1])
        assert entry is not None
        entry["status"] = "busy"
    else:
        ledger.settings.memory.park_blocked_minutes = 0
    _queue_a_spawn(ledger, ctx, free)

    assert ledger.park_blocked_coders(claude.listing, utcnow()) == []
    assert claude.commands("stop") == []
    assert _row(ledger, coder[1])["parked_at"] is None


def test_a_failed_stop_clears_a_blocked_coders_park(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _blocked_coder(ledger, claude, ctx, "c1")
    _queue_a_spawn(ledger, ctx, free)
    claude.fail["stop"] = "boom"

    assert ledger.park_blocked_coders(claude.listing, utcnow()) == []

    row = _row(ledger, coder[1])
    assert row["parked_at"] is None and row["state"] != "parked"


def test_a_parked_blocked_coder_resumes_when_its_lead_answers(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _blocked_coder(ledger, claude, ctx, "c1")
    _queue_a_spawn(ledger, ctx, free)
    ledger.park_blocked_coders(claude.listing, utcnow())
    ledger.message_post(*ctx.lead, coder[0], "use the second option", type="change")
    free["mb"] = 64_000

    resumed = ledger.resume_parked()

    assert [r["agent"]["name"] for r in resumed] == [coder[0]]
    assert claude.resumed != []
    row = ledger.conn.execute("SELECT * FROM agents WHERE name = ?", (coder[0],)).fetchone()
    assert row["parked_at"] is None


def test_a_parked_blocked_coder_raises_no_crashed_finding(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _blocked_coder(ledger, claude, ctx, "c1")
    _queue_a_spawn(ledger, ctx, free)
    ledger.park_blocked_coders(claude.listing, utcnow())

    found = watchdog.scan(ledger.conn, claude.listing, utcnow(), WatchdogSettings())

    assert [f for f in found if f.name == coder[0] and f.kind == "crashed"] == []


def test_the_watchdog_parks_a_blocked_coder_for_a_queued_spawn(
    ledger: Ledger, claude: MovingClaude, free: dict, host: Path
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _blocked_coder(ledger, claude, ctx, "c1")
    _queue_a_spawn(ledger, ctx, free)
    dog = watchdog.Watchdog(
        host, ledger.conn, ledger.settings.watchdog, exit_server=lambda: None, ledger=ledger
    )

    dog.tick(utcnow())

    assert _row(ledger, coder[1])["parked_at"] is not None


def _watchdog(host: Path, ledger: Ledger) -> watchdog.Watchdog:
    return watchdog.Watchdog(
        host, ledger.conn, ledger.settings.watchdog, exit_server=lambda: None, ledger=ledger
    )


def test_the_watchdog_stops_a_listed_entry_of_a_released_agent_once_two_passes_see_it(
    ledger: Ledger, claude: MovingClaude, free: dict, host: Path
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _spawn_coder(ledger, ctx)
    ledger.agent_release(*ctx.lead, coder[1])
    _dormant(claude, coder[1])
    claude.calls.clear()
    dog = _watchdog(host, ledger)

    dog.tick(utcnow())
    assert _stops(claude) == []
    dog.tick(utcnow())
    assert _stops(claude) == [coder[1][:8]]
    dog.tick(utcnow())
    assert _stops(claude) == [coder[1][:8]]
    (event,) = [
        r["reason"]
        for r in ledger.conn.execute(
            "SELECT reason FROM agent_events WHERE agent_id = ? AND to_state = 'orphan_stopped'",
            (coder[1],),
        )
    ]
    assert f"stopped session {coder[1][:8]}" in event


def test_an_entry_that_one_pass_saw_and_the_next_did_not_starts_the_count_again(
    ledger: Ledger, claude: MovingClaude, free: dict, host: Path
) -> None:
    ctx = _bootstrap(ledger, claude)
    coder = _spawn_coder(ledger, ctx)
    ledger.agent_release(*ctx.lead, coder[1])
    _dormant(claude, coder[1])
    claude.calls.clear()
    dog = _watchdog(host, ledger)

    dog.tick(utcnow())
    entry = claude.entry(coder[1])
    assert entry is not None
    entry["status"] = "stopped"
    dog.tick(utcnow())
    _dormant(claude, coder[1])
    dog.tick(utcnow())

    assert _stops(claude) == []


def test_the_watchdog_stops_an_earlier_session_of_a_live_agent_but_not_its_current_one(
    ledger: Ledger, claude: MovingClaude, free: dict, host: Path
) -> None:
    ctx = _bootstrap(ledger, claude)
    old_id = ctx.manager[1]
    _dormant(claude, old_id)
    ledger.agent_resume(*ctx.lead, "mgr-p1-phase-1")
    new_id = claude.resumed[0]
    _dormant(claude, old_id)
    _dormant(claude, new_id)
    claude.calls.clear()
    dog = _watchdog(host, ledger)

    for _ in range(3):
        dog.tick(utcnow())

    assert _stops(claude) == [old_id[:8]]


# -- the watchdog --------------------------------------------------------------------------------


def test_a_wake_up_unsent_for_minutes_is_reported(ledger: Ledger, claude: MovingClaude) -> None:
    ctx = _bootstrap(ledger, claude)
    ledger.message_post(*ctx.lead, "mgr-p1-phase-1", "module-1 is done", type="change")
    settings = WatchdogSettings(unsent_wakeup_minutes=3)
    later = utcnow() + timedelta(minutes=4)
    findings = watchdog.scan(ledger.conn, claude.listing, later, settings)
    unsent = [f for f in findings if f.kind == "wake_unsent"]
    assert [f.name for f in unsent] == ["mgr-p1-phase-1"]
    assert "lead-p1-module-1 has owed it a wake-up for 4 minutes" in unsent[0].detail
    assert not [
        f
        for f in watchdog.scan(ledger.conn, claude.listing, utcnow(), settings)
        if f.kind == "wake_unsent"
    ]


def test_a_spawn_queued_for_minutes_is_reported_on_its_parent(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, name)
    settings = WatchdogSettings(queued_spawn_minutes=10)

    def queued(at: datetime) -> list[watchdog.Finding]:
        found = watchdog.scan(ledger.conn, claude.listing, at, settings)
        return [f for f in found if f.kind == "spawn_queued"]

    assert queued(utcnow()) == []
    late = queued(utcnow() + timedelta(minutes=11))
    assert [f.name for f in late] == ["lead-p1-module-1"]
    assert f"its spawn of {name} (coder) has waited 11 minutes" in late[0].detail
    assert "1000 MB free" in late[0].detail
    settings.queued_spawn_minutes = 0
    assert queued(utcnow() + timedelta(minutes=11)) == []


def test_the_watchdog_tick_runs_the_memory_passes(
    ledger: Ledger, claude: MovingClaude, free: dict, host: Path
) -> None:
    ctx = _bootstrap(ledger, claude)
    name = _brief_coder(ledger, ctx, "c1")
    free["mb"] = 1_000
    ledger.agent_spawn(*ctx.lead, name)
    free["mb"] = 64_000
    dog = watchdog.Watchdog(
        host, ledger.conn, ledger.settings.watchdog, exit_server=lambda: None, ledger=ledger
    )
    dog.tick(utcnow())
    state = ledger.conn.execute("SELECT state FROM spawn_queue").fetchone()["state"]
    assert state == "started"


def test_the_memory_settings_load_from_the_settings_file(tmp_path: Path) -> None:
    defaults = load_settings(make_host(tmp_path / "a", settings_text()))
    assert defaults.memory.headroom_mb == 1_500
    assert defaults.memory.park_idle_parents is True
    assert defaults.memory.park_blocked_minutes == 10
    assert defaults.watchdog.unsent_wakeup_minutes == 5
    swaps = [
        ("headroom_mb: 1500", "headroom_mb:"),
        ("park_idle_parents: true", "park_idle_parents: false"),
        ("park_blocked_minutes: 10", "park_blocked_minutes: 0"),
    ]
    changed = load_settings(make_host(tmp_path / "b", settings_text(swaps=swaps)))
    assert changed.memory.headroom_mb is None
    assert changed.memory.park_idle_parents is False
    assert changed.memory.park_blocked_minutes == 0
    assert Settings.from_snapshot(changed.snapshot()).memory == changed.memory


def test_parking_an_agent_twice_for_the_same_reason_logs_it_once(
    ledger: Ledger, claude: MovingClaude, free: dict
) -> None:
    ctx = _bootstrap(ledger, claude)
    _park_manager(ledger, claude, ctx)
    free["mb"] = 1_000
    for body in ("one", "two"):
        ledger.message_post(*ctx.lead, "mgr-p1-phase-1", body, type="change")
        events.handle_owed(ledger, {"session_id": ctx.lead[1]})
    parked = ledger.conn.execute(
        "SELECT COUNT(*) AS n FROM agent_events WHERE agent_id = ? AND to_state = 'parked'",
        (ctx.manager[1],),
    ).fetchone()["n"]
    assert parked == 1
