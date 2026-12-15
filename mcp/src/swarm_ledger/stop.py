from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import env, notify, pauses
from .clock import utcnow
from .db import row_dict, write_tx
from .identity import LedgerError
from .pause import SOURCES
from .queries import live_run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ledger.py stop",
        description="Pause the live run and stop every one of its sessions now.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="host repo root; default: cwd")
    parser.add_argument("--reason", default="the user is taking over", help="why the run stops")
    parser.add_argument("--sender", default="the user", help="who stops the run")
    parser.add_argument("--source", choices=SOURCES, default="outside_session")
    args = parser.parse_args(argv)
    root = (args.repo or env.repo_root()).resolve()
    ledger = env.open_ledger(root)
    reason = args.reason.strip() or "the user is taking over"
    try:
        notice = None
        with write_tx(ledger.conn) as conn:
            run = live_run(conn)
            if run is None:
                raise LedgerError("no active or paused run")
            if run["state"] == "active":
                notice = pauses.user_pause(
                    conn,
                    run,
                    pauses.user_command_oracle(conn, run["run_id"]),
                    reason,
                    args.sender,
                    args.source,
                    ledger.settings.channels_for("run_paused"),
                    utcnow(),
                )
            else:
                # A stopped run must not resume by itself.
                conn.execute(
                    "UPDATE runs SET pause_check = NULL WHERE run_id = ?", (run["run_id"],)
                )
    except LedgerError as exc:
        sys.stderr.write(f"cannot stop the run: {exc}\n")
        return 1
    notify.deliver(notice)
    try:
        stopped, failed = ledger.halt_sessions(run["run_id"])
    except LedgerError as exc:
        sys.stderr.write(f"the run is paused, but its sessions were not stopped: {exc}\n")
        return 1
    result = row_dict(ledger.conn, "runs", "run_id", run["run_id"])
    print(json.dumps(result | {"stopped": stopped, "failed": failed}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
