from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from . import env, frontmatter, serve
from .agentfiles import MODEL_NAME, agent_file_path, oracle_file_model
from .db import open_readonly
from .identity import EFFORT_LEVELS, ROLES, LedgerError
from .queries import live_run
from .settings import DEFAULT_EFFORT, DEFAULT_MODELS, SETTINGS_PATH, load_settings

MODEL_CHOICES = ("fable", "opus", "sonnet", "haiku")
DEFAULT_LEVEL = "default"
DEFAULT_CAP, OFF = "default", "off"


def document(root: Path) -> dict:
    settings = load_settings(root)
    roles = []
    for role in ROLES:
        if role == "driver" and not agent_file_path(root, role).is_file():
            continue
        approved = list(settings.models.get(role, []))
        if role == "oracle":
            started = oracle_file_model(root, approved)
            approved = [started] if started else []
        roles.append({"role": role, "models": approved, "effort": settings.effort.get(role)})
    listed = [model for entry in roles for model in entry["models"]]
    raw = _frontmatter(root / SETTINGS_PATH).get("parallelism_cap")
    return {
        "roles": roles,
        "model_choices": list(dict.fromkeys([*MODEL_CHOICES, *listed])),
        "efforts": [*EFFORT_LEVELS, DEFAULT_LEVEL],
        "parallelism_cap": settings.parallelism_cap,
        "cap_default": raw is None or str(raw).strip() == "",
    }


def _frontmatter(path: Path) -> dict:
    if not path.is_file():
        return {}
    parts = frontmatter.split(path.read_text(encoding="utf-8"))
    loaded = frontmatter.parse(parts[0]) if parts else None
    return loaded if isinstance(loaded, dict) else {}


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _keeping_comment(line: str, old: str) -> str:
    found = re.search(r"\s+#.*$", old)
    return line + found.group() if found else line


def set_key(head: list[str], block: str | None, key: str, value: str) -> list[str]:
    if block is None:
        line = f"{key}: {value}".rstrip()
        for i, existing in enumerate(head):
            if re.match(rf"{re.escape(key)}\s*:", existing):
                return [*head[:i], _keeping_comment(line, existing), *head[_end_of(head, i) :]]
        return [*head, line]

    start = next(
        (i for i, line in enumerate(head) if re.match(rf"{re.escape(block)}\s*:", line)), None
    )
    if start is None:
        return [*head, f"{block}:", f"  {key}: {value}".rstrip()]
    if not re.fullmatch(rf"{re.escape(block)}\s*:\s*(#.*)?", head[start]):
        raise LedgerError(f"{block} is written on one line; edit it in the settings file")

    end = start + 1
    while end < len(head) and (not head[end].strip() or head[end][0] in " #"):
        end += 1
    children = [
        i for i in range(start + 1, end) if head[i].strip() and head[i].lstrip()[0] not in "#-"
    ]
    width = _indent(head[children[0]]) if children else 2
    line = f"{' ' * width}{key}: {value}".rstrip()
    for i in children:
        if _indent(head[i]) == width and re.match(rf"\s*{re.escape(key)}\s*:", head[i]):
            return [*head[:i], _keeping_comment(line, head[i]), *head[_end_of(head, i) :]]
    return [*head[: start + 1], line, *head[start + 1 :]]


# The lines after `i` that belong to its value: deeper ones, and list items at its own indent.
def _end_of(head: list[str], i: int) -> int:
    width, end = _indent(head[i]), i + 1
    while end < len(head):
        line = head[end]
        item = line.lstrip().startswith("- ")
        if line.strip() and (_indent(line) > width or (item and _indent(line) == width)):
            end += 1
            continue
        break
    return end


def edit_file(path: Path, changes: list[tuple[str | None, str, str]]) -> None:
    text = path.read_bytes().decode("utf-8") if path.is_file() else "---\n---\n"
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    closing = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if not lines or lines[0].strip() != "---" or closing is None:
        raise LedgerError(f"{path.name} has no frontmatter block")
    head = lines[1:closing]
    for block, key, value in changes:
        head = set_key(head, block, key, value)
    frontmatter.parse("\n".join(head))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temp.write_bytes(newline.join(["---", *head, *lines[closing:], ""]).encode("utf-8"))
    os.replace(temp, path)


def apply(
    root: Path,
    role: str | None = None,
    models: list[str] | None = None,
    effort: str | None = None,
    cap: str | None = None,
    reset: bool = False,
) -> None:
    if reset:
        if role not in ROLES:
            raise LedgerError(f"name a role: {', '.join(ROLES)}")
        models, effort = list(DEFAULT_MODELS[role]), DEFAULT_EFFORT[role]
    changes: list[tuple[str | None, str, str]] = []
    if (models is not None or effort is not None) and role not in ROLES:
        raise LedgerError(f"name a role: {', '.join(ROLES)}")
    if models is not None:
        if not models or not all(MODEL_NAME.fullmatch(model) for model in models):
            raise LedgerError(f"{models} is not a list of model names")
        changes.append(("models", str(role), f"[{', '.join(models)}]"))
    if effort is not None:
        if effort not in (*EFFORT_LEVELS, DEFAULT_LEVEL):
            raise LedgerError(f"unknown effort {effort!r}")
        # An effort block replaces every built-in default, so a new one names every role.
        if "effort" not in _frontmatter(root / SETTINGS_PATH):
            current = load_settings(root).effort
            changes += [("effort", name, level) for name, level in current.items() if name != role]
        changes.append(("effort", str(role), "" if effort == DEFAULT_LEVEL else effort))
    if cap is not None:
        if cap not in (DEFAULT_CAP, OFF) and not (cap.isdigit() and int(cap) > 0):
            raise LedgerError(
                f"parallelism_cap takes a number, {DEFAULT_CAP}, or {OFF}, not {cap!r}"
            )
        changes.append((None, "parallelism_cap", {DEFAULT_CAP: "", OFF: "0"}.get(cap, cap)))
    if not changes:
        return
    edit_file(root / SETTINGS_PATH, changes)
    # The Oracle starts on its role file's model, over models.oracle.
    if role == "oracle" and models and agent_file_path(root, "oracle").is_file():
        edit_file(agent_file_path(root, "oracle"), [(None, "model", models[0])])
    _stop_idle_server(root)


# A server reads the settings once. A live run keeps its server: agents held by a pause may
# still be finishing a turn that calls it.
def _stop_idle_server(root: Path) -> None:
    found = serve.answering(root)
    if found is None or _has_live_run(root):
        return
    try:
        serve._stop_server(found[0], found[1], root)
    except LedgerError as exc:
        sys.stderr.write(f"the setting changed, but the ledger server did not stop: {exc}\n")


def _has_live_run(root: Path) -> bool:
    path = env.db_path_for(root)
    if not path.is_file():
        return False
    conn = open_readonly(path)
    try:
        return live_run(conn) is not None
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ledger.py configure",
        description="Print the role models, efforts, and session cap, after any change named.",
    )
    parser.add_argument("--repo", type=Path, default=None, help="host repo root; default: cwd")
    parser.add_argument("--role", choices=ROLES)
    parser.add_argument("--models", help="the role's approved models, comma separated")
    parser.add_argument(
        "--reset", action="store_true", help="restore the role's shipped model and effort"
    )
    parser.add_argument("--effort", choices=(*EFFORT_LEVELS, DEFAULT_LEVEL))
    parser.add_argument("--parallelism-cap", help=f"a number, {DEFAULT_CAP}, or {OFF}")
    args = parser.parse_args(argv)
    root = (args.repo or env.repo_root()).resolve()
    models = None if args.models is None else [m.strip() for m in args.models.split(",")]
    try:
        apply(root, args.role, models, args.effort, args.parallelism_cap, args.reset)
        print(json.dumps(document(root)))
    except (LedgerError, frontmatter.FrontmatterError, OSError) as exc:
        sys.stderr.write(f"cannot change the settings: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
