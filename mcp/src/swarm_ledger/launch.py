from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Literal

from . import env, setup
from .sessions import child_env, claude_binary, dev_channel_args
from .sessions import plugin_load_problem as _plugin_load_problem

Mode = Literal["interactive", "bg", "headless"]


def _ensure_server(repo: Path) -> str:
    from .serve import ensure_server

    return ensure_server(repo)


def _oracle_model(repo: Path) -> str | None:
    from .agentfiles import oracle_model
    from .settings import load_settings

    return oracle_model(repo, load_settings(repo).models.get("oracle", []))


def _session_options(repo: Path, role: str, model: str | None, ledger_url: str) -> list[str]:
    from .agentfiles import session_options
    from .settings import load_settings

    settings = load_settings(repo)
    return session_options(
        repo,
        role,
        model,
        ledger_url,
        effort=settings.effort.get(role),
        prompt_cache_ttl=settings.prompt_cache_ttl.get(role),
        permission_mode=settings.permission_mode.get(role),
    )


def repo_slug(repo: Path) -> str:
    return re.sub(r"[^a-z0-9]+", "-", repo.resolve().name.lower()).strip("-") or "repo"


def oracle_session_name(repo: Path, started: float | None = None) -> str:
    # A launch-unique name: a stale session, local or over Remote Control, can keep an old name
    # and receive the messages meant for this Oracle.
    stamp = time.strftime("%m%d-%H%M%S", time.localtime(started))
    return f"{repo_slug(repo)}-oracle-{stamp}"


def oracle_command(
    repo: Path, prompt: str, ledger_url: str, mode: Mode, name: str | None = None
) -> list[str]:
    options = _session_options(repo, "oracle", _oracle_model(repo), ledger_url)
    claude = claude_binary()
    dev = dev_channel_args()
    if mode == "headless":
        return [claude, "-p", *options, "--output-format", "stream-json", "--verbose", *dev]
    # The prompt goes first: --allowedTools takes a space-separated list and swallows a
    # prompt that follows it.
    head = [claude, prompt]
    if mode == "bg":
        head += ["--bg", "--name", name or oracle_session_name(repo)]
    return [*head, *options, *dev]


def _needs_setup(repo: Path) -> bool:
    if not (repo / setup.SHIM_PATH).is_file() or setup.is_outdated(repo):
        return True
    # Driver's role file is conditional on cartographer and a driver plugin, so its
    # absence alone never triggers a re-run of setup.
    return any(not setup.role_file(repo, role).is_file() for role in setup.CORE_ROLES)


def _run(command: list[str], repo: Path, prompt: str, mode: Mode, transcript: Path | None) -> int:
    headless = mode == "headless"
    if headless and transcript is not None:
        transcript.parent.mkdir(parents=True, exist_ok=True)
    with transcript.open("wb") if headless and transcript is not None else nullcontext() as out:
        return subprocess.run(
            command,
            input=prompt.encode("utf-8") if headless else None,
            stdout=out,
            cwd=repo,
            env=child_env(),
        ).returncode


def choose_oracle_model(repo: Path, named: str | None) -> str | None:
    from .agentfiles import oracle_file_model, set_oracle_override
    from .settings import load_settings

    approved = load_settings(repo).models.get("oracle", [])
    set_oracle_override(repo, named)
    if named is None:
        model = oracle_file_model(repo, approved)
        print(f"The Oracle starts on {model}, its role file's model. Name another with --model.")
        if model and approved and model != approved[0]:
            role_file = setup.role_file(repo, "oracle").relative_to(repo).as_posix()
            sys.stderr.write(
                f"warning: the Oracle's role file names {model}, but the first entry of "
                f"models.oracle is {approved[0]}. The role file wins. To start on {approved[0]} "
                f"for one launch, pass --model {approved[0]}; to change it for every launch, "
                f"edit model in {role_file}.\n"
            )
        return model
    print(f"The Oracle starts on {named}, the model you named, for this launch.")
    if named not in approved:
        sys.stderr.write(
            f"warning: {named} is not in models.oracle ({', '.join(approved) or 'empty'}). It "
            "runs this launch only; add it to models.oracle in "
            ".claude/sentinel-swarm.local.md to approve it for future runs.\n"
        )
    return named


def launch(
    repo: Path,
    prompt: str,
    mode: Mode,
    transcript: Path | None = None,
    model: str | None = None,
) -> int:
    repo = repo.resolve()
    if _needs_setup(repo):
        report = setup.run_setup(repo)
        print(report.text(with_trust=mode == "interactive" or report.trusted))
    if mode != "interactive" and not setup.is_trusted(repo):
        sys.stderr.write(setup.trust_instructions(repo) + "\n")
        return 1
    problem = _plugin_load_problem(repo)
    if problem is not None:
        sys.stderr.write(
            f"cannot start the Oracle: the sentinel-swarm plugin does not load in {repo}, so "
            f"its mod would not gate the roles: {problem}\n"
        )
        return 1
    name = oracle_session_name(repo)
    try:
        choose_oracle_model(repo, model)
        command = oracle_command(repo, prompt, _ensure_server(repo), mode, name)
    except Exception as exc:
        sys.stderr.write(f"cannot start the Oracle: {exc}\n")
        return 1
    try:
        code = _run(command, repo, prompt, mode, transcript)
    except OSError as exc:
        sys.stderr.write(f"cannot start {command[0]}: {exc}. Set SENTINEL_SWARM_CLAUDE.\n")
        return 1
    if mode == "bg" and code == 0:
        print(f"The Oracle runs in the background as {name}.")
        print("Watch it in agent view or with: claude agents")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ledger.py launch")
    parser.add_argument("--repo", type=Path, default=None, help="host repo root; default: cwd")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--bg", action="store_true", help="start the Oracle as a background session")
    group.add_argument("--headless", action="store_true", help="run the Oracle with claude -p")
    parser.add_argument("--transcript", type=Path, help="with --headless: the stream-json file")
    parser.add_argument(
        "--model", default=None, help="the Oracle's model for this launch, over its role file's"
    )
    parser.add_argument("prompt")
    args = parser.parse_args(argv)
    env.utf8_stdout()
    if args.transcript is not None and not args.headless:
        parser.error("--transcript works only with --headless")
    mode: Mode = "bg" if args.bg else "headless" if args.headless else "interactive"
    named = (args.model or "").strip() or None
    if named is not None:
        from .agentfiles import MODEL_NAME

        if not MODEL_NAME.fullmatch(named):
            parser.error(f"--model {named!r} is not a model name")
    return launch(args.repo or Path.cwd(), args.prompt, mode, args.transcript, named)


if __name__ == "__main__":
    sys.exit(main())
