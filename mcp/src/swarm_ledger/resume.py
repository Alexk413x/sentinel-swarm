from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import env, pauses, serve, setup
from .clock import utcnow
from .db import row_dict, write_tx
from .identity import LedgerError
from .queries import live_run


# A resume is not held back by a setup that fails: stdout stays the run's JSON.
def _refresh_setup(root: Path) -> None:
    if not setup.is_outdated(root):
        return
    try:
        setup.refresh(root)
    except (LedgerError, setup.SetupError, OSError, ValueError) as exc:
        sys.stderr.write(f"setup did not refresh this repo after the plugin update: {exc}\n")
        return
    sys.stderr.write("setup refreshed this repo after a plugin update\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ledger.py resume",
        description="Resume a paused run from outside the Oracle's session.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="host repo root; default: cwd")
    parser.add_argument("--sender", default="the user", help="who resumes the run")
    args = parser.parse_args(argv)
    root = (args.repo or env.repo_root()).resolve()
    ledger = env.open_ledger(root)
    try:
        with write_tx(ledger.conn) as conn:
            run = live_run(conn)
            if run is None:
                raise LedgerError("no active run")
            if run["state"] != "paused":
                raise LedgerError("the run is not paused")
            pauses.user_resume(
                conn, run, pauses.user_command_oracle(conn, run["run_id"]), args.sender, utcnow()
            )
    except LedgerError as exc:
        sys.stderr.write(f"cannot resume the run: {exc}\n")
        return 1
    _refresh_setup(root)
    # The watchdog that wakes the Oracle runs in the ledger server, which exits while paused.
    # The run was paused a moment ago, so a server from another version may be replaced.
    try:
        serve.ensure_server(root, replace_active=True)
    except LedgerError as exc:
        sys.stderr.write(
            f"the run is active, but the ledger server did not start: {exc}\n"
            "Run ledger.py serve --detach, then type continue in the Oracle's row.\n"
        )
        return 1
    print(json.dumps(row_dict(ledger.conn, "runs", "run_id", run["run_id"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
