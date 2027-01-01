from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from swarm_ledger import agentfiles, auth, launch, setup

URL = "http://127.0.0.1:5123/mcp"


class Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        stdout = kwargs.get("stdout")
        if stdout is not None:
            stdout.write(b'{"type":"result"}\n')
        self.calls.append({"command": command, **kwargs})
        return subprocess.CompletedProcess(command, 0)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("SENTINEL_SWARM_CLAUDE", "claude-under-test")
    repo = tmp_path / "My Host"
    (repo / ".git" / "info").mkdir(parents=True)
    servers: list[Path] = []

    def ensure_server(root: Path) -> str:
        servers.append(root)
        auth.ensure_token(root)
        return URL

    monkeypatch.setattr(launch, "_ensure_server", ensure_server)
    problems: list[str | None] = [None]
    monkeypatch.setattr(launch, "_plugin_load_problem", lambda root: problems[0])
    recorder = Recorder()
    monkeypatch.setattr(launch.subprocess, "run", recorder)
    return {
        "repo": repo,
        "config": config,
        "servers": servers,
        "run": recorder,
        "problems": problems,
    }


def _trust(config: Path, repo: Path) -> None:
    (config / ".claude.json").write_text(
        json.dumps({"projects": {repo.resolve().as_posix(): {"hasTrustDialogAccepted": True}}}),
        encoding="utf-8",
    )


def _option(command: list[str], flag: str) -> str:
    return command[command.index(flag) + 1]


def test_the_oracle_does_not_inherit_the_parent_sessions_variables(env, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("SOME_USER_VAR", "kept")

    launch.main(["--repo", str(env["repo"]), "Build hello.py"])

    child = env["run"].calls[-1]["env"]
    assert "CLAUDE_CODE_CHILD_SESSION" not in child
    assert "CLAUDECODE" not in child
    assert child["SOME_USER_VAR"] == "kept"


def test_interactive_puts_the_prompt_first_and_builds_the_flags(env):
    code = launch.main(["--repo", str(env["repo"]), "Build hello.py"])

    assert code == 0
    call = env["run"].calls[-1]
    command = call["command"]
    assert command[:2] == ["claude-under-test", "Build hello.py"]
    assert "--bg" not in command
    assert _option(command, "--agent") == "swarm-oracle"
    assert _option(command, "--model") == "opus"
    assert "--permission-mode" not in command
    assert "--strict-mcp-config" in command
    config = json.loads(_option(command, "--mcp-config"))
    assert config["mcpServers"]["swarm-ledger"] == {
        "type": "http",
        "url": URL,
        "headers": {"Authorization": f"Bearer {auth.read_token(env['repo'])}"},
    }
    assert config["mcpServers"]["codebase-kg"] == {
        "command": setup.python_command(),
        "args": [".sentinel-swarm/hook.py", "mcp", "codebase-kg@alexk413x", "codebase-kg"],
    }
    tools = _option(command, "--allowedTools").split(",")
    assert "mcp__swarm-ledger__run_start" in tools
    assert "mcp__swarm-ledger" not in tools
    assert "ToolSearch" in tools
    assert {"TaskCreate", "TaskUpdate", "TaskList", "TaskGet"} <= set(tools)
    assert "Agent" not in tools
    assert json.loads(_option(command, "--settings")) == {
        "worktree": {"bgIsolation": "none"},
        "preferredNotifChannel": "notifications_disabled",
        "inputNeededNotifEnabled": False,
        "agentPushNotifEnabled": True,
        "autoMemoryEnabled": False,
        "claudeMdExcludes": [(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "CLAUDE.md").as_posix()],
    }
    assert call["cwd"] == env["repo"].resolve()
    assert env["servers"] == [env["repo"].resolve()]


def test_the_role_file_model_and_the_permission_mode_setting_are_used(env):
    setup.run_setup(env["repo"])
    path = setup.role_file(env["repo"], "oracle")
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("model: opus", "model: fable"), encoding="utf-8")
    settings = env["repo"] / ".claude" / "sentinel-swarm.local.md"
    head = settings.read_text(encoding="utf-8") if settings.is_file() else "---\n---\n"
    settings.write_text(
        head.replace("---\n", "---\npermission_mode:\n  oracle: plan\n", 1), encoding="utf-8"
    )

    launch.main(["--repo", str(env["repo"]), "go"])

    command = env["run"].calls[-1]["command"]
    assert _option(command, "--model") == "fable"
    assert _option(command, "--permission-mode") == "plan"


def test_a_role_file_model_that_is_not_the_first_approved_model_warns_and_still_wins(
    env, capsys: pytest.CaptureFixture[str]
):
    setup.run_setup(env["repo"])
    path = setup.role_file(env["repo"], "oracle")
    path.write_text(
        path.read_text(encoding="utf-8").replace("model: opus", "model: fable"), "utf-8"
    )

    launch.main(["--repo", str(env["repo"]), "go"])

    assert _option(env["run"].calls[-1]["command"], "--model") == "fable"
    err = capsys.readouterr().err
    assert err.count("warning:") == 1
    assert "fable" in err and "opus" in err
    assert "role file wins" in err
    assert "--model opus" in err
    assert ".claude/agents/swarm-oracle.md" in err


def test_a_role_file_model_that_matches_the_first_approved_model_does_not_warn(
    env, capsys: pytest.CaptureFixture[str]
):
    setup.run_setup(env["repo"])

    launch.main(["--repo", str(env["repo"]), "go"])

    assert "warning" not in capsys.readouterr().err


def test_a_model_named_at_launch_does_not_warn_about_the_role_file(
    env, capsys: pytest.CaptureFixture[str]
):
    setup.run_setup(env["repo"])
    path = setup.role_file(env["repo"], "oracle")
    path.write_text(
        path.read_text(encoding="utf-8").replace("model: opus", "model: fable"), "utf-8"
    )

    launch.main(["--repo", str(env["repo"]), "--model", "opus", "go"])

    assert "role file" not in capsys.readouterr().err


def test_an_oracle_file_without_a_model_uses_the_approved_list(env):
    setup.run_setup(env["repo"])
    path = setup.role_file(env["repo"], "oracle")
    path.write_text(path.read_text(encoding="utf-8").replace("model: opus\n", ""), encoding="utf-8")

    launch.main(["--repo", str(env["repo"]), "go"])

    command = env["run"].calls[-1]["command"]
    assert _option(command, "--model") == "opus"


def test_a_model_the_user_names_at_launch_overrides_the_role_file_once(
    env, capsys: pytest.CaptureFixture[str]
):
    setup.run_setup(env["repo"])

    launch.main(["--repo", str(env["repo"]), "--model", "fable", "go"])
    assert _option(env["run"].calls[-1]["command"], "--model") == "fable"
    assert "The Oracle starts on fable, the model you named" in capsys.readouterr().out
    assert agentfiles.oracle_model(env["repo"], ["opus", "fable"]) == "fable"

    launch.main(["--repo", str(env["repo"]), "go"])
    assert _option(env["run"].calls[-1]["command"], "--model") == "opus"
    assert agentfiles.oracle_model(env["repo"], ["opus", "fable"]) == "opus"


def test_a_named_model_off_the_list_warns_and_suggests_adding_it(
    env, capsys: pytest.CaptureFixture[str]
):
    setup.run_setup(env["repo"])

    assert launch.main(["--repo", str(env["repo"]), "--model", "sonnet", "go"]) == 0

    assert _option(env["run"].calls[-1]["command"], "--model") == "sonnet"
    err = capsys.readouterr().err
    assert "sonnet is not in models.oracle" in err
    assert "add it to models.oracle" in err


def test_a_broken_role_file_is_reported(env, capsys: pytest.CaptureFixture[str]):
    setup.run_setup(env["repo"])
    setup.role_file(env["repo"], "oracle").write_text("no frontmatter\n", encoding="utf-8")

    assert launch.main(["--repo", str(env["repo"]), "go"]) == 1
    assert env["run"].calls == []
    assert "cannot start the Oracle" in capsys.readouterr().err


def test_missing_role_files_run_setup_first(env):
    launch.main(["--repo", str(env["repo"]), "go"])

    for role in setup.CORE_ROLES:
        assert setup.role_file(env["repo"], role).is_file()
    assert (env["repo"] / ".sentinel-swarm" / "hook.py").is_file()


def test_present_role_files_skip_setup(env, monkeypatch: pytest.MonkeyPatch):
    setup.run_setup(env["repo"])

    def fail(repo: Path):
        raise AssertionError("setup ran again")

    monkeypatch.setattr(launch.setup, "run_setup", fail)

    assert launch.main(["--repo", str(env["repo"]), "go"]) == 0


@pytest.mark.parametrize("flag", ["--bg", "--headless"])
def test_bg_and_headless_refuse_an_untrusted_repo(
    env, capsys: pytest.CaptureFixture[str], flag: str
):
    code = launch.main(["--repo", str(env["repo"]), flag, "go"])

    assert code == 1
    assert env["run"].calls == []
    assert env["servers"] == []
    err = capsys.readouterr().err
    assert "not trusted" in err
    assert f'cd "{env["repo"].resolve()}" && claude' in err


def test_bg_prints_the_trust_instructions_once(env, capsys: pytest.CaptureFixture[str]):
    launch.main(["--repo", str(env["repo"]), "--bg", "go"])

    captured = capsys.readouterr()
    assert (captured.out + captured.err).count("is not trusted yet") == 1
    assert "wrote .claude/agents/swarm-oracle.md" in captured.out


def test_interactive_setup_reports_the_trust_step(env, capsys: pytest.CaptureFixture[str]):
    launch.main(["--repo", str(env["repo"]), "go"])

    assert capsys.readouterr().out.count("is not trusted yet") == 1


def test_bg_names_the_oracle_session_after_the_repo(env, capsys: pytest.CaptureFixture[str]):
    _trust(env["config"], env["repo"])

    code = launch.main(["--repo", str(env["repo"]), "--bg", "Build hello.py"])

    assert code == 0
    command = env["run"].calls[-1]["command"]
    assert command[:4] == ["claude-under-test", "Build hello.py", "--bg", "--name"]
    assert re.fullmatch(r"my-host-oracle-\d{4}-\d{6}", command[4])
    assert command[4] in capsys.readouterr().out


def test_headless_pipes_the_prompt_into_the_transcript(env, tmp_path: Path):
    _trust(env["config"], env["repo"])
    transcript = tmp_path / "out" / "transcript.jsonl"

    code = launch.main(
        ["--repo", str(env["repo"]), "--headless", "--transcript", str(transcript), "Build it"]
    )

    assert code == 0
    call = env["run"].calls[-1]
    command = call["command"]
    assert command[:2] == ["claude-under-test", "-p"]
    assert "Build it" not in command
    assert call["input"] == b"Build it"
    assert command[-3:] == ["--output-format", "stream-json", "--verbose"]
    assert transcript.read_text(encoding="utf-8") == '{"type":"result"}\n'


def test_transcript_needs_headless(env):
    with pytest.raises(SystemExit):
        launch.main(["--repo", str(env["repo"]), "--transcript", "t.jsonl", "go"])


def test_bg_and_headless_exclude_each_other(env):
    with pytest.raises(SystemExit):
        launch.main(["--repo", str(env["repo"]), "--bg", "--headless", "go"])


def test_a_missing_claude_binary_is_reported(env, monkeypatch, capsys):
    def missing(command: list[str], **kwargs: Any):
        raise FileNotFoundError(command[0])

    monkeypatch.setattr(launch.subprocess, "run", missing)

    assert launch.main(["--repo", str(env["repo"]), "go"]) == 1
    assert "SENTINEL_SWARM_CLAUDE" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [[], ["--bg"], ["--headless"]])
def test_dev_channels_go_last_in_every_mode(env, monkeypatch: pytest.MonkeyPatch, flags):
    _trust(env["config"], env["repo"])
    monkeypatch.setenv("CLAUDE_DEV_CHANNELS", "plugin:q@m,server:x")

    assert launch.main(["--repo", str(env["repo"]), *flags, "Build hello.py"]) == 0
    command = env["run"].calls[-1]["command"]
    expected = ["--dangerously-load-development-channels", "plugin:q@m", "server:x"]
    assert command[-len(expected) :] == expected
    assert command.count("--dangerously-load-development-channels") == 1


@pytest.mark.parametrize("flags", [[], ["--bg"], ["--headless"]])
def test_no_launch_loads_a_channel_of_its_own(env, capsys: pytest.CaptureFixture[str], flags):
    _trust(env["config"], env["repo"])

    assert launch.main(["--repo", str(env["repo"]), *flags, "Build hello.py"]) == 0
    command = env["run"].calls[-1]["command"]
    assert "--dangerously-load-development-channels" not in command
    assert "swarm-events" not in " ".join(command)
    assert "development channel" not in capsys.readouterr().out


@pytest.mark.parametrize("flags", [[], ["--bg"], ["--headless"]])
def test_a_plugin_that_does_not_load_stops_the_launch(
    env, capsys: pytest.CaptureFixture[str], flags: list[str]
):
    _trust(env["config"], env["repo"])
    env["problems"][0] = "claude plugin list shows sentinel-swarm: ✘ failed to load"
    assert launch.main(["--repo", str(env["repo"]), *flags, "build it"]) == 1
    assert env["run"].calls == []
    assert env["servers"] == []
    assert "failed to load" in capsys.readouterr().err
