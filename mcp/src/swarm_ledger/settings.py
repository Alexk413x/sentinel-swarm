from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, TypeVar

from . import frontmatter, pricing
from .permissions import PERMISSION_MODES
from .rubric import Thresholds

_DEFAULT_RUNTIME = {
    "oracle": "session",
    "manager": "session",
    "lead": "session",
    "coder": "session",
    "driver": "session",
}
_DEFAULT_MODELS = {
    "oracle": ["opus"],
    "manager": ["opus"],
    "lead": ["sonnet"],
    "coder": ["haiku"],
    "driver": ["sonnet"],
}
DEFAULT_MODELS: dict[str, list[str]] = _DEFAULT_MODELS
DEFAULT_EFFORT = dict.fromkeys(_DEFAULT_MODELS, "medium") | {"lead": "low", "coder": "low"}
SETTINGS_PATH = Path(".claude") / "sentinel-swarm.local.md"
DEFAULT_PARALLELISM_CAP = 16
NOTIFY_CHANNELS = ("push",)
# Older settings files name these: a bare one reads as no channel, not as the default.
RETIRED_CHANNELS = ("os",)
NOTIFY_EVENT_DEFAULTS: dict[str, bool] = {
    "needs_user": True,
    "run_stalled": True,
    "run_paused": True,
    "pause_reminder": True,
    "run_resumed": True,
    "oracle_unreachable": True,
    "rubric_floor": True,
    "driver": True,
    "phase_approved": True,
    "module_approved": False,
    "run_finished": True,
}
DEFAULT_MAX_WORKERS = 8
DEFAULT_HEADROOM_MB = 1500
DEFAULT_PARK_BLOCKED_MINUTES = 10
_FALSE_WORDS = frozenset({"false", "no", "off", "0"})
PATH_COMMAND_KEYS = ("test_command_by_path", "lint_command_by_path", "build_command_by_path")
PROFILE_KEYS = ("test_command", "build_command", "lint_command", *PATH_COMMAND_KEYS)
SHELL_OPERATORS = re.compile(r"[;&|<>`\n]|\$\(")
TEST_SCOPES = ("file", "module", "phase", "full")
DEFAULT_TEST_TIMEOUT_S = 600
DEFAULT_PERMISSION_HOLD_S = 300
DEFAULT_COMPACT_TOKENS = 150_000


def normalize_budget(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    try:
        minutes = int(str(raw).strip())
    except ValueError:
        return None
    return minutes if minutes > 0 else None


def normalize_max_workers(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return DEFAULT_MAX_WORKERS
    try:
        workers = int(str(raw).strip())
    except ValueError:
        return DEFAULT_MAX_WORKERS
    return max(0, workers)


def normalize_test_timeout(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return DEFAULT_TEST_TIMEOUT_S
    try:
        seconds = int(str(raw).strip())
    except ValueError:
        return DEFAULT_TEST_TIMEOUT_S
    return seconds if seconds > 0 else DEFAULT_TEST_TIMEOUT_S


def normalize_hold_seconds(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return DEFAULT_PERMISSION_HOLD_S
    try:
        seconds = int(str(raw).strip())
    except ValueError:
        return DEFAULT_PERMISSION_HOLD_S
    return max(0, seconds)


def normalize_compact_tokens(raw: object) -> int:
    if raw is None or isinstance(raw, bool):
        return DEFAULT_COMPACT_TOKENS
    try:
        tokens = int(str(raw).strip().replace("_", ""))
    except ValueError:
        return DEFAULT_COMPACT_TOKENS
    return max(0, tokens)


def normalize_text_list(raw: object) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if item is not None and str(item).strip()]


def normalize_scope_commands(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {
        scope: str(raw[scope]).strip()
        for scope in TEST_SCOPES
        if raw.get(scope) is not None and str(raw[scope]).strip()
    }


def normalize_path_prefix(raw: object) -> str | None:
    text = str(raw).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if text.startswith("/") or re.match(r"[A-Za-z]:", text):
        return None
    if any(segment in ("", ".", "..") for segment in text.split("/")):
        return None
    return text


def normalize_path_commands(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    found: dict[str, str] = {}
    for key, value in raw.items():
        prefix = normalize_path_prefix(key)
        command = str(value).strip() if value is not None else ""
        if prefix is not None and command:
            found[prefix] = command
    return found


def normalize_parallelism_cap(raw: object) -> int | None:
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        return DEFAULT_PARALLELISM_CAP
    try:
        cap = int(str(raw).strip())
    except ValueError:
        return DEFAULT_PARALLELISM_CAP
    return cap if cap > 0 else None


def normalize_notify(raw: object) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return list(NOTIFY_CHANNELS)
    wanted = {str(item).strip().lower() for item in raw}
    return [channel for channel in NOTIFY_CHANNELS if channel in wanted]


def _event_switch(raw: object, default: bool) -> bool | list[str]:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in (*NOTIFY_CHANNELS, *RETIRED_CHANNELS):
        raw = [raw]
    if not isinstance(raw, list):
        return default
    wanted = {str(item).strip().lower() for item in raw}
    return [channel for channel in NOTIFY_CHANNELS if channel in wanted]


def normalize_notify_events(raw: object) -> dict[str, bool | list[str]]:
    given = raw if isinstance(raw, dict) else {}
    return {
        event: _event_switch(given[event], default) if event in given else default
        for event, default in NOTIFY_EVENT_DEFAULTS.items()
    }


def channels_for(
    event: str, default: Sequence[str], events: Mapping[str, bool | list[str]] | None
) -> list[str]:
    switch = (events or {}).get(event, NOTIFY_EVENT_DEFAULTS[event])
    if switch is True:
        return list(default)
    if switch is False:
        return []
    return [channel for channel in NOTIFY_CHANNELS if channel in switch]


@dataclass
class EscalationSettings:
    rounds: int = 3
    attempts_per_round: int = 3
    test_cap: int = 10


@dataclass
class WatchdogSettings:
    interval_seconds: int = 30
    stuck_minutes: int = 15
    spin_failures: int = 5
    context_pct: int = 80
    context_window: int | None = None
    # Context window by model family (a substring of the model name, lower case), and
    # "default" for any other model. A family with no entry keeps the built-in window.
    context_windows: dict[str, int] = field(default_factory=dict)
    idle_exit_minutes: int = 15
    unsent_wakeup_minutes: int = 5
    queued_spawn_minutes: int = 10
    remind_minutes: int = 30


@dataclass
class MemorySettings:
    headroom_mb: int | None = DEFAULT_HEADROOM_MB
    park_idle_parents: bool = True
    park_blocked_minutes: int = DEFAULT_PARK_BLOCKED_MINUTES


@dataclass
class SessionNotifications:
    alerts: bool = False
    push: bool = False


def _switched_on(raw: object) -> bool:
    return str(raw).strip().lower() not in _FALSE_WORDS | {"", "none"}


def normalize_session_notifications(raw: object) -> SessionNotifications:
    fields_ = raw if isinstance(raw, dict) else {}
    return SessionNotifications(
        alerts=_switched_on(fields_.get("alerts")), push=_switched_on(fields_.get("push"))
    )


def normalize_context_windows(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    found: dict[str, int] = {}
    for family, window in raw.items():
        if isinstance(window, bool) or not str(family).strip():
            continue
        try:
            tokens = int(str(window).strip().replace("_", ""))
        except ValueError:
            continue
        if tokens > 0:
            found[str(family).strip().lower()] = tokens
    return found


def normalize_memory(raw: object) -> MemorySettings:
    data = raw if isinstance(raw, dict) else {}
    headroom: int | None = DEFAULT_HEADROOM_MB
    if "headroom_mb" in data:
        try:
            headroom = max(0, int(str(data["headroom_mb"]).strip()))
        except ValueError:
            headroom = None
    park = str(data.get("park_idle_parents", True)).strip().lower()
    blocked = DEFAULT_PARK_BLOCKED_MINUTES
    if "park_blocked_minutes" in data and not isinstance(data["park_blocked_minutes"], bool):
        try:
            blocked = max(0, int(str(data["park_blocked_minutes"]).strip()))
        except ValueError:
            pass
    return MemorySettings(
        headroom_mb=headroom,
        park_idle_parents=park not in _FALSE_WORDS,
        park_blocked_minutes=blocked,
    )


def normalize_commands(raw: object) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    commands: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        run = str(item.get("run") or "").strip()
        if not name or not run:
            continue
        commands.append(
            {
                "name": name,
                "run": run,
                "cwd": str(item.get("cwd") or ".").strip() or ".",
                "interpreter": str(item.get("interpreter") or "").strip(),
            }
        )
    return commands


def command_line(command: dict[str, str]) -> str:
    line = " ".join(part for part in (command["interpreter"], command["run"]) if part)
    cwd = command["cwd"]
    if cwd in ("", "."):
        return line
    return f"cd {cwd} && {line}"


_Section = TypeVar("_Section", Thresholds, EscalationSettings, WatchdogSettings)


@dataclass
class Settings:
    runtime: dict[str, str] = field(default_factory=lambda: dict(_DEFAULT_RUNTIME))
    models: dict[str, list[str]] = field(
        default_factory=lambda: {role: list(models) for role, models in _DEFAULT_MODELS.items()}
    )
    rubric: Thresholds = field(default_factory=Thresholds)
    escalation: EscalationSettings = field(default_factory=EscalationSettings)
    watchdog: WatchdogSettings = field(default_factory=WatchdogSettings)
    memory: MemorySettings = field(default_factory=MemorySettings)
    test_command: str | None = None
    build_command: str | None = None
    lint_command: str | None = None
    test_command_by_scope: dict[str, str] = field(default_factory=dict)
    # Repo-relative path prefix to a test command template: a file under the prefix, or a
    # module, phase, or full run that reaches it, runs that command.
    test_command_by_path: dict[str, str] = field(default_factory=dict)
    # Same shape for lint (a file under the prefix) and build (a full run builds every prefix).
    lint_command_by_path: dict[str, str] = field(default_factory=dict)
    build_command_by_path: dict[str, str] = field(default_factory=dict)
    test_timeout_s: int = DEFAULT_TEST_TIMEOUT_S
    full_target: str | None = None
    allowed_skips: list[str] = field(default_factory=list)
    slow_tests: list[str] = field(default_factory=list)
    # Named host commands the Coder's and Manager's shell gates allow, each with its working
    # directory and interpreter: {"name", "run", "cwd", "interpreter"}.
    commands: list[dict[str, str]] = field(default_factory=list)
    parallelism_cap: int | None = DEFAULT_PARALLELISM_CAP
    time_budget_minutes: int | None = None
    # Empty means repo_check tries main, then master, then reports no base branch.
    base_branch: str | None = None
    commit_phases: bool = True
    # Per-role --effort for agent_spawn; a role with no entry runs at its model's default.
    effort: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_EFFORT))
    # Per-role promptCacheTtl ("5m" or "1h") for agent_spawn; a role with no entry keeps the
    # Claude Code default.
    prompt_cache_ttl: dict[str, str] = field(default_factory=dict)
    # Per-role --permission-mode; a role with no entry gets no flag, so Claude Code applies the
    # user's own permissions.defaultMode.
    permission_mode: dict[str, str] = field(default_factory=dict)
    # Per-role cap on that role's own live sessions in the run, on top of parallelism_cap.
    role_parallelism_cap: dict[str, int] = field(default_factory=dict)
    notify: list[str] = field(default_factory=lambda: list(NOTIFY_CHANNELS))
    session_notifications: SessionNotifications = field(default_factory=SessionNotifications)
    notify_events: dict[str, bool | list[str]] = field(
        default_factory=lambda: dict(NOTIFY_EVENT_DEFAULTS)
    )
    user_context: bool = False
    max_workers: int = DEFAULT_MAX_WORKERS
    permission_hold_seconds: int = DEFAULT_PERMISSION_HOLD_S
    compact_tokens: int = DEFAULT_COMPACT_TOKENS
    # "lead": the Lead scores each handoff. "coder": a fresh Coder reviews it first.
    review: str = "lead"
    # USD per million tokens by model family, merged onto pricing.DEFAULT_PRICES:
    # {family: {input, output, cache_read, cache_write_5m, cache_write_1h}}.
    pricing: dict[str, dict[str, float]] = field(default_factory=dict)

    def snapshot(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)

    @classmethod
    def from_snapshot(cls, text: str) -> Settings:
        data = json.loads(text)
        return cls(
            **{
                **data,
                "rubric": Thresholds(**data["rubric"]),
                "escalation": EscalationSettings(**data["escalation"]),
                "watchdog": WatchdogSettings(**data["watchdog"]),
                "memory": MemorySettings(**(data.get("memory") or {})),
                "session_notifications": SessionNotifications(
                    **(data.get("session_notifications") or {})
                ),
            }
        )

    def channels_for(self, event: str) -> list[str]:
        return channels_for(event, self.notify, self.notify_events)

    def test_template(self, scope: str) -> str | None:
        return self.test_command_by_scope.get(scope) or self.test_command

    def full_build_parts(self) -> list[tuple[str | None, str]]:
        parts: list[tuple[str | None, str]] = []
        if self.build_command:
            parts.append((None, self.build_command))
        parts.extend(sorted(self.build_command_by_path.items()))
        return parts

    def full_build_text(self) -> str | None:
        parts = self.full_build_parts()
        return " ; ".join(command for _, command in parts) if parts else None

    def adopt_profile(self, snapshot: str | None) -> None:
        try:
            data = json.loads(snapshot or "{}")
        except ValueError:
            return
        if isinstance(data, dict):
            for key in PROFILE_KEYS:
                if key in data:
                    value = data[key]
                    setattr(
                        self,
                        key,
                        normalize_path_commands(value) if key in PATH_COMMAND_KEYS else value,
                    )


def _frontmatter(text: str) -> dict[str, Any]:
    parts = frontmatter.split(text)
    if parts is None:
        return {}
    loaded = frontmatter.parse(parts[0])
    return loaded if isinstance(loaded, dict) else {}


def _section(cls: type[_Section], raw: dict[str, Any] | None) -> _Section:
    data = raw or {}
    defaults = cls()
    return cls(**{f.name: data.get(f.name, getattr(defaults, f.name)) for f in fields(cls)})


def load_settings(repo_root: Path) -> Settings:
    path = repo_root / SETTINGS_PATH
    data: dict[str, Any] = {}
    if path.is_file():
        data = _frontmatter(path.read_text(encoding="utf-8"))

    defaults = Settings()

    runtime = dict(defaults.runtime)
    runtime.update(data.get("runtime") or {})

    models = {role: list(approved) for role, approved in defaults.models.items()}
    for role, approved in (data.get("models") or {}).items():
        if approved:
            models[role] = list(approved)

    rubric = _section(Thresholds, data.get("rubric"))
    escalation = _section(EscalationSettings, data.get("escalation"))
    watchdog = _section(WatchdogSettings, data.get("watchdog"))
    watchdog.context_windows = normalize_context_windows(watchdog.context_windows)
    price_overrides = pricing.normalize_overrides(data.get("pricing"))
    pricing.configure(price_overrides)
    memory = normalize_memory(data.get("memory"))

    effort = (
        {role: str(level) for role, level in (data.get("effort") or {}).items() if level}
        if "effort" in data
        else dict(DEFAULT_EFFORT)
    )
    prompt_cache_ttl = {
        role: str(ttl) for role, ttl in (data.get("prompt_cache_ttl") or {}).items() if ttl
    }
    permission_mode = {
        role: str(mode).strip()
        for role, mode in (data.get("permission_mode") or {}).items()
        if mode and str(mode).strip() in PERMISSION_MODES
    }
    role_parallelism_cap = {
        role: int(cap) for role, cap in (data.get("role_parallelism_cap") or {}).items() if cap
    }

    return Settings(
        runtime=runtime,
        models=models,
        rubric=rubric,
        escalation=escalation,
        watchdog=watchdog,
        memory=memory,
        test_command=data.get("test_command") or defaults.test_command,
        build_command=data.get("build_command") or defaults.build_command,
        lint_command=data.get("lint_command") or defaults.lint_command,
        test_command_by_scope=normalize_scope_commands(data.get("test_command_by_scope")),
        test_command_by_path=normalize_path_commands(data.get("test_command_by_path")),
        lint_command_by_path=normalize_path_commands(data.get("lint_command_by_path")),
        build_command_by_path=normalize_path_commands(data.get("build_command_by_path")),
        test_timeout_s=normalize_test_timeout(data.get("test_timeout_s")),
        full_target=str(data["full_target"]).strip() or None
        if data.get("full_target") is not None
        else None,
        allowed_skips=normalize_text_list(data.get("allowed_skips")),
        slow_tests=normalize_text_list(data.get("slow_tests")),
        commands=normalize_commands(data.get("commands")),
        parallelism_cap=normalize_parallelism_cap(data.get("parallelism_cap")),
        time_budget_minutes=normalize_budget(data.get("time_budget_minutes")),
        base_branch=data.get("base_branch") or defaults.base_branch,
        commit_phases=str(data.get("commit_phases", True)).strip().lower() not in _FALSE_WORDS,
        effort=effort,
        prompt_cache_ttl=prompt_cache_ttl,
        permission_mode=permission_mode,
        role_parallelism_cap=role_parallelism_cap,
        notify=normalize_notify(data.get("notify")),
        session_notifications=normalize_session_notifications(data.get("session_notifications")),
        notify_events=normalize_notify_events(data.get("notify_events")),
        user_context=_switched_on(data.get("user_context")),
        max_workers=normalize_max_workers(data.get("max_workers")),
        permission_hold_seconds=normalize_hold_seconds(data.get("permission_hold_seconds")),
        compact_tokens=normalize_compact_tokens(data.get("compact_tokens")),
        pricing=price_overrides,
        review="coder" if str(data.get("review")).strip().lower() == "coder" else "lead",
    )
