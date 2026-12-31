from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Callable

from . import panel

TEXT_CHARS = 300
DEFAULT_INTERVAL_S = 15.0
PHASE_PREFIX = "phase_id:"


def _cut(text: object) -> str | None:
    if text is None:
        return None
    flat = " ".join(str(text).split())
    return flat if len(flat) <= TEXT_CHARS else flat[: TEXT_CHARS - 1] + "…"


def _phases(agents: list[dict]) -> list[dict]:
    found: dict[str, dict] = {}

    def walk(nodes: list[dict]) -> None:
        for node in nodes:
            for task in [node.get("task"), *(node.get("tasks") or [])]:
                if task is not None and str(task.get("id", "")).startswith(PHASE_PREFIX):
                    found.setdefault(task["id"], task)
            walk(node.get("children") or [])

    walk(agents)
    ordered = sorted(found.values(), key=lambda task: int(task["id"][len(PHASE_PREFIX) :]))
    return [{"name": task["name"], "state": task["state"]} for task in ordered]


def summarize(document: dict) -> dict:
    repo = Path(document["repo"])
    base: dict = {"repo": str(repo), "name": repo.name}
    if document.get("error"):
        return {**base, "error": document["error"], "run": None}
    if not document["runs"]:
        return {**base, "run": None}
    view = document["runs"][0]
    run, waiting = view["run"], view["waiting"]
    return {
        **base,
        "run": {
            "run_id": run["run_id"],
            "state": run["state"],
            "ended": run["ended_at"] is not None,
            "outcome": _cut(run["outcome"]),
            "branch": run["branch"],
            "elapsed_s": run["elapsed_s"],
        },
        "phases": _phases(view["agents"]),
        "sessions": {key: view["counts"][key] for key in ("live", "working", "queued")},
        "paused": _cut(waiting["paused"]),
        "questions": [
            {"directive_id": q["directive_id"], "question": _cut(q["question"])}
            for q in waiting["questions"]
        ],
        "permissions": [
            {
                "request_id": p["request_id"],
                "agent": p["agent"],
                "tool": p["tool"],
                "summary": _cut(p["summary"]),
            }
            for p in waiting["permissions"]
        ],
        "findings": [
            {"kind": f["kind"], "agent": f["agent"], "detail": _cut(f["detail"])}
            for f in waiting["findings"]
        ],
        "directives": [
            {
                "directive_id": d["directive_id"],
                "status": d["status"],
                "outcome": d["outcome"],
                "note": _cut(d["note"]),
            }
            for d in view["directives"]
        ],
    }


def _token(entry: dict) -> str:
    stable = json.loads(json.dumps(entry))
    stable.pop("sessions", None)
    if stable.get("run"):
        stable["run"].pop("elapsed_s", None)
    return hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()[:12]


def read(repos: list[Path]) -> dict:
    entries = [summarize(panel.document(root)) for root in repos]
    for entry in entries:
        entry["token"] = _token(entry)
    return {"repos": entries}


def wait(
    repos: list[Path],
    since: dict[str, str],
    timeout_s: float,
    interval_s: float = DEFAULT_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    deadline = clock() + timeout_s
    while True:
        document = read(repos)
        changed = [
            entry["name"]
            for entry in document["repos"]
            if since.get(entry["name"]) != entry["token"]
        ]
        if changed or clock() >= deadline:
            return {**document, "changed": changed, "timed_out": not changed}
        sleep(min(interval_s, max(0.0, deadline - clock())))


def _since(pairs: list[str]) -> dict[str, str]:
    since: dict[str, str] = {}
    for pair in pairs:
        name, sep, token = pair.partition("=")
        if not sep or not name or not token:
            raise ValueError(f"--since takes <repo name>=<token>, not {pair!r}")
        since[name] = token
    return since


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ledger.py fleet",
        description=(
            "Print a short status of the newest run in each repo, read-only. With --wait, "
            "return when a repo's status differs from its --since token, or at the timeout."
        ),
    )
    parser.add_argument(
        "--repo", type=Path, action="append", required=True, help="a host repo root; repeat it"
    )
    parser.add_argument("--wait", type=float, default=None, help="seconds to wait for a change")
    parser.add_argument(
        "--since",
        action="append",
        default=[],
        help="<repo name>=<token> from an earlier call; a repo with no token counts as changed",
    )
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S, help="seconds")
    args = parser.parse_args(argv)
    repos = [root.resolve() for root in args.repo]
    names = [root.name for root in repos]
    if len(set(names)) != len(names):
        parser.error("two repos share a folder name; fleet tells repos apart by it")
    try:
        since = _since(args.since)
    except ValueError as exc:
        parser.error(str(exc))
    document = (
        read(repos) if args.wait is None else wait(repos, since, args.wait, max(1.0, args.interval))
    )
    sys.stdout.write(json.dumps(document, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
