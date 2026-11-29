from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from functools import lru_cache
from pathlib import Path

WINDOWS = "windows"
WSL = "wsl"
OTHER = "other"
WINDOWS_SIDE = "windows"
WSL_PREFIX = "wsl"
CHECK_TIMEOUT_S = 5.0

_INTEROP = "/proc/sys/fs/binfmt_misc/WSLInterop"
_VERSION = "/proc/version"
_MOUNTS = "/proc/mounts"
_DRIVE_PATH = re.compile(r"^([A-Za-z]):(?:[\\/](.*))?$", re.DOTALL)
_MNT_PATH = re.compile(r"^/mnt/([A-Za-z])(?:/(.*))?$", re.DOTALL)
_DISTRO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SHARED_FILESYSTEMS = frozenset({"9p", "drvfs"})

Run = Callable[..., "subprocess.CompletedProcess[bytes]"]


class CheckFailed(Exception):
    pass


def detect_wsl(
    environ: Mapping[str, str] | None = None,
    exists: Callable[[str], bool] = os.path.exists,
    read_version: Callable[[], str] | None = None,
) -> bool:
    env = os.environ if environ is None else environ
    if env.get("WSL_DISTRO_NAME") or exists(_INTEROP):
        return True
    try:
        text = read_version() if read_version else Path(_VERSION).read_text(errors="replace")
    except OSError:
        return False
    return "microsoft" in text.lower()


@lru_cache(maxsize=1)
def in_wsl() -> bool:
    return sys.platform.startswith("linux") and detect_wsl()


def host_kind(platform: str | None = None, wsl: bool | None = None) -> str:
    platform = platform or sys.platform
    if platform == "win32":
        return WINDOWS
    if platform.startswith("linux") and (in_wsl() if wsl is None else wsl):
        return WSL
    return OTHER


def side(
    platform: str | None = None,
    wsl: bool | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    kind = host_kind(platform, wsl)
    if kind == WINDOWS:
        return WINDOWS_SIDE
    if kind == WSL:
        distro = (os.environ if environ is None else environ).get("WSL_DISTRO_NAME")
        return f"{WSL_PREFIX}:{distro}" if distro else WSL_PREFIX
    return platform or sys.platform


def _segments(rest: str | None) -> list[str]:
    return [part for part in re.split(r"[\\/]+", rest or "") if part]


def to_local(path_str: str, kind: str | None = None) -> str:
    kind = kind or host_kind()
    if kind == WSL:
        match = _DRIVE_PATH.match(path_str)
        if match:
            return "/".join(["/mnt/" + match.group(1).lower(), *_segments(match.group(2))])
    elif kind == WINDOWS:
        match = _MNT_PATH.match(path_str)
        if match:
            drive = match.group(1).upper() + ":\\"
            return drive + "\\".join(_segments(match.group(2)))
    return path_str


def windows_form(path_str: str, kind: str | None = None) -> str:
    if (kind or host_kind()) == OTHER:
        return path_str
    return to_local(path_str, WINDOWS)


def is_shared_drive_path(path_str: str, kind: str | None = None) -> bool:
    return (kind or host_kind()) == WSL and _MNT_PATH.match(path_str) is not None


def fold_case(path_str: str, kind: str | None = None) -> str:
    return path_str.lower() if is_shared_drive_path(path_str, kind) else path_str


def _unescape_mount(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def filesystem_type(path_str: str, mounts_text: str) -> str | None:
    best = ("", None)
    for line in mounts_text.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        mount = _unescape_mount(fields[1]).rstrip("/") or "/"
        under = path_str == mount or path_str.startswith(mount.rstrip("/") + "/")
        if under and len(mount) >= len(best[0]):
            best = (mount, fields[2])
    return best[1]


def on_shared_filesystem(
    path: Path, kind: str | None = None, mounts_text: str | None = None
) -> bool:
    if (kind or host_kind()) != WSL:
        return False
    if mounts_text is None:
        try:
            mounts_text = Path(_MOUNTS).read_text(errors="replace")
        except OSError:
            return False
    return filesystem_type(os.path.abspath(path), mounts_text) in _SHARED_FILESYSTEMS


def crosses_boundary(own: str, other: str) -> bool:
    def known(label: str) -> bool:
        return label == WINDOWS_SIDE or label.partition(":")[0] == WSL_PREFIX

    return own != other and known(own) and known(other)


def _text(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace").replace("\x00", "")


def _creationflags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _execute(argv: list[str], run: Run) -> subprocess.CompletedProcess[bytes]:
    try:
        return run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=CHECK_TIMEOUT_S,
            creationflags=_creationflags(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckFailed(f"{argv[0]} did not run: {exc}") from None


def _windows_pid_alive(pid: int, run: Run) -> bool:
    done = _execute(["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], run)
    out = _text(done.stdout).strip()
    if done.returncode != 0 or not out:
        raise CheckFailed(f"tasklist.exe returned {done.returncode} with {out[:120]!r}")
    for row in csv.reader(out.splitlines()):
        if len(row) > 1 and row[1].strip() == str(pid):
            return True
    return False


def _wsl_pid_alive(distro: str, pid: int, run: Run) -> bool:
    if distro and not _DISTRO.match(distro):
        raise CheckFailed(f"the distribution name {distro!r} is not valid")
    target = ["-d", distro] if distro else []
    done = _execute(["wsl.exe", *target, "-e", "kill", "-0", str(pid)], run)
    if done.returncode == 0:
        return True
    detail = " ".join((_text(done.stderr) + _text(done.stdout)).lower().split())
    if "no such process" in detail:
        return False
    if "not permitted" in detail:
        return True
    raise CheckFailed(f"wsl.exe returned {done.returncode} with {detail[:120]!r}")


def pid_alive_on(other: str, pid: int, run: Run = subprocess.run) -> bool:
    if other == WINDOWS_SIDE:
        return _windows_pid_alive(pid, run)
    return _wsl_pid_alive(other.partition(":")[2], pid, run)


def to_windows_path(path: Path, run: Run = subprocess.run) -> str | None:
    try:
        done = run(
            ["wslpath", "-w", str(path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=CHECK_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    converted = _text(done.stdout).strip()
    return converted if done.returncode == 0 and converted else None
