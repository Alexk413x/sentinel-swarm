from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import bootstrap_module

from swarm_ledger import configure
from swarm_ledger.db import write_tx
from swarm_ledger.identity import LedgerError
from swarm_ledger.ledger import Ledger
from swarm_ledger.settings import SETTINGS_PATH, load_settings

TEMPLATE = Path(__file__).resolve().parents[2] / "templates" / "sentinel-swarm.local.md.example"


def _settings_file(root: Path, text: str) -> Path:
    path = root / SETTINGS_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_change_keeps_every_other_line_of_the_template(tmp_path: Path) -> None:
    path = _settings_file(tmp_path, TEMPLATE.read_text(encoding="utf-8"))
    before = path.read_text(encoding="utf-8").splitlines()

    configure.apply(tmp_path, "coder", models=["opus"])
    configure.apply(tmp_path, "coder", effort="high")
    configure.apply(tmp_path, cap="4")

    settings = load_settings(tmp_path)
    assert settings.models["coder"] == ["opus"]
    assert settings.models["lead"] == ["sonnet"]
    assert (settings.effort["coder"], settings.effort["lead"]) == ("high", "low")
    assert settings.parallelism_cap == 4
    after = path.read_text(encoding="utf-8").splitlines()
    assert len(after) == len(before)
    assert sum(a != b for a, b in zip(before, after)) == 3


def test_the_first_effort_keeps_the_other_roles_at_their_default(tmp_path: Path) -> None:
    configure.apply(tmp_path, "lead", effort="high")

    effort = load_settings(tmp_path).effort
    assert effort["lead"] == "high"
    assert (effort["coder"], effort["oracle"]) == ("low", "medium")


def test_the_default_level_leaves_the_role_without_an_effort(tmp_path: Path) -> None:
    configure.apply(tmp_path, "lead", effort="default")

    assert "lead" not in load_settings(tmp_path).effort


def test_a_block_list_is_replaced_whole(tmp_path: Path) -> None:
    _settings_file(tmp_path, "---\nmodels:\n  lead:\n  - opus\n  - sonnet\n  coder: [haiku]\n---\n")

    configure.apply(tmp_path, "lead", models=["sonnet"])

    settings = load_settings(tmp_path)
    assert (settings.models["lead"], settings.models["coder"]) == (["sonnet"], ["haiku"])


def test_the_oracle_model_goes_to_its_role_file_too(tmp_path: Path) -> None:
    role_file = tmp_path / ".claude" / "agents" / "swarm-oracle.md"
    role_file.parent.mkdir(parents=True)
    role_file.write_text("---\nname: swarm-oracle\nmodel: opus\n---\nbody\n", encoding="utf-8")

    configure.apply(tmp_path, "oracle", models=["fable"])

    assert (
        role_file.read_text(encoding="utf-8")
        == "---\nname: swarm-oracle\nmodel: fable\n---\nbody\n"
    )
    assert configure.document(tmp_path)["roles"][0]["models"] == ["fable"]


@pytest.mark.parametrize(
    ("cap", "expected", "default"),
    [("off", None, False), ("7", 7, False), ("32", 32, False), ("default", 16, True)],
)
def test_the_cap_is_read_back(
    tmp_path: Path, cap: str, expected: int | None, default: bool
) -> None:
    configure.apply(tmp_path, cap="3")
    configure.apply(tmp_path, cap=cap)

    document = configure.document(tmp_path)
    assert (document["parallelism_cap"], document["cap_default"]) == (expected, default)


@pytest.mark.parametrize(
    "change",
    [
        {"role": "coder", "models": []},
        {"role": "coder", "models": ["a b"]},
        {"cap": "0"},
        {"models": ["opus"]},
    ],
)
def test_a_bad_value_writes_nothing(tmp_path: Path, change: dict) -> None:
    with pytest.raises(LedgerError):
        configure.apply(tmp_path, **change)

    assert not (tmp_path / SETTINGS_PATH).exists()


@pytest.mark.parametrize(("live", "stops"), [(False, 1), (True, 0)])
def test_a_change_stops_the_server_only_with_no_live_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: bool, stops: int
) -> None:
    stopped: list[Path] = []
    monkeypatch.setattr(configure.serve, "answering", lambda root: ({}, {}))
    monkeypatch.setattr(configure.serve, "_stop_server", lambda i, h, root: stopped.append(root))
    monkeypatch.setattr(configure, "_has_live_run", lambda root: live)

    configure.apply(tmp_path, "coder", models=["haiku"])

    assert len(stopped) == stops


def test_a_paused_run_is_a_live_run(ledger: Ledger) -> None:
    bootstrap_module(ledger)
    with write_tx(ledger.conn) as conn:
        conn.execute("UPDATE runs SET state = 'paused'")

    assert configure._has_live_run(ledger.repo_root)


def test_the_command_prints_the_settings_after_the_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = configure.main(["--repo", str(tmp_path), "--role", "coder", "--models", "haiku"])

    roles = {r["role"]: r for r in json.loads(capsys.readouterr().out)["roles"]}
    assert code == 0
    assert roles["coder"]["models"] == ["haiku"]
    assert "driver" not in roles


def test_a_changed_line_keeps_its_comment(tmp_path: Path) -> None:
    path = _settings_file(tmp_path, "---\nmodels:\n  coder: [haiku]  # my choice\n---\n")

    configure.apply(tmp_path, "coder", models=["sonnet"])

    assert "  coder: [sonnet]  # my choice\n" in path.read_text(encoding="utf-8")


def test_the_screen_lists_models_from_largest_to_smallest(tmp_path: Path) -> None:
    assert configure.document(tmp_path)["model_choices"] == ["fable", "opus", "sonnet", "haiku"]


def test_reset_restores_a_roles_shipped_model_and_effort(tmp_path: Path) -> None:
    configure.apply(tmp_path, role="coder", models=["opus", "sonnet"], effort="max")

    configure.apply(tmp_path, role="coder", reset=True)

    settings = load_settings(tmp_path)
    assert (settings.models["coder"], settings.effort["coder"]) == (["haiku"], "low")
