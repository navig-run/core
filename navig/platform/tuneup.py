"""Looking after this PC: outdated programs, start-up entries and disposable files.

Behind ``navig system updates | startup | junk | tuneup``. Every function answers or
acts on one thing and returns data; rendering and confirmation belong to the command.

Three rules keep it safe to run on a machine somebody works on:

* Junk is a short fixed list of caches and temp folders. Downloads, the desktop and
  documents are never on it, and links are never followed out of a listed folder.
* Switching a start-up entry off writes the same flag Task Manager writes, so the entry
  stays and can be switched back on.
* An unattended update never guesses: winget pairs some programs with the wrong package
  and shows their version as ``< x`` or ``Unknown``; those are reported and left alone.
"""

from __future__ import annotations

import csv
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from navig.platform import capabilities

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
#: Where 32-bit installers register for every user, and where Windows keeps their switch.
RUN_KEY_32 = r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY_32 = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run32"

#: Seconds before one installer is given up on.
UPGRADE_TIMEOUT = 1800

#: ``winget`` exit codes that need their own next step (unsigned HRESULTs).
_WINGET_CODES: dict[int, tuple[str, str]] = {
    0: ("updated", ""),
    0x8A15002B: ("current", "nothing newer fits this computer"),
    0x8A15007D: ("needs-user", "installed for your user only: run again from a normal terminal"),
    0x8A150056: ("needs-user", "refuses to run as administrator: run again from a normal terminal"),
    0x8A150109: ("reboot", "finishes after a restart"),
    0x8A15010A: ("reboot", "needs a restart first"),
    0x8A150101: ("in-use", "the program is open: close it and run again"),
    0x8A150066: ("in-use", "the program is open: close it and run again"),
}


class TuneupError(RuntimeError):
    """The machine could not answer; the message says why."""


# ── programs ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Upgrade:
    name: str
    id: str
    version: str
    available: str

    @property
    def certain(self) -> bool:
        """False when winget only guessed which package this program is."""
        return not self.version.startswith("<") and self.version.lower() != "unknown"


@dataclass(frozen=True)
class UpgradeResult:
    id: str
    state: str  # updated | current | needs-user | reboot | in-use | failed
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.state in ("updated", "current", "reboot")


def _run(args: list[str], timeout: float) -> tuple[int, str]:
    from navig.platform.windows_utils import run_with_graceful_timeout

    try:
        done = run_with_graceful_timeout(
            args,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as exc:
        raise TuneupError(f"{args[0]} is not installed on this computer") from exc
    except subprocess.TimeoutExpired as exc:
        raise TuneupError(f"{args[0]} did not finish within {int(timeout)} s") from exc
    return done.returncode, done.stdout or ""


def parse_winget_upgrades(text: str) -> list[Upgrade]:
    """Rows of ``winget upgrade``. Columns come from the header, whatever its language."""
    lines = [line.rsplit("\r", 1)[-1] for line in text.replace("\r\n", "\n").split("\n")]
    rows: list[Upgrade] = []
    for i, line in enumerate(lines):
        if i == 0 or not re.fullmatch(r"-{20,}\s*", line):
            continue
        starts = [m.start() for m in re.finditer(r"\S+", lines[i - 1])]
        if len(starts) < 4:
            continue
        for row in lines[i + 1 :]:
            # The table ends at the first line that does not put a value in each column.
            if len(row) <= starts[3] or any(row[s - 1] != " " for s in starts[1:4]):
                break
            cells = [row[a:b].strip() for a, b in zip(starts, [*starts[1:], None], strict=True)]
            if " " in cells[1] or not all(cells[:4]):
                break
            rows.append(Upgrade(*cells[:4]))
    return rows


def list_upgrades(run: Callable[[list[str], float], tuple[int, str]] = _run) -> list[Upgrade]:
    if not capabilities.is_windows():
        raise TuneupError("program updates are read through winget, which only Windows has")
    code, out = run(
        ["winget", "upgrade", "--include-unknown", "--accept-source-agreements", "--disable-interactivity"],
        180,
    )
    rows = parse_winget_upgrades(out)
    if code & 0xFFFFFFFF not in (0, 0x8A15002B) and not rows:
        last = next((x.strip() for x in reversed(out.splitlines()) if x.strip()), "no output")
        raise TuneupError(f"winget failed: {last}")
    return rows


def upgrade(
    package_id: str, run: Callable[[list[str], float], tuple[int, str]] = _run
) -> UpgradeResult:
    """Update one program silently. A failure is a result, so the rest still run."""
    try:
        code, out = run(
            [
                "winget", "upgrade", "--id", package_id, "--exact", "--silent", "--include-unknown",
                "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity",
            ],
            UPGRADE_TIMEOUT,
        )
    except TuneupError as exc:
        return UpgradeResult(package_id, "failed", str(exc))
    code &= 0xFFFFFFFF
    if code in _WINGET_CODES:
        return UpgradeResult(package_id, *_WINGET_CODES[code])
    last = next((x.strip() for x in reversed(out.splitlines()) if re.search(r"\w{3}", x)), "")
    return UpgradeResult(package_id, "failed", f"{last} (0x{code:08X})".strip())


# ── start-up ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StartupEntry:
    name: str
    command: str
    scope: str  # user | machine | machine32
    enabled: bool


def _hive(scope: str):  # noqa: ANN202 — a winreg handle constant
    import winreg

    return winreg.HKEY_CURRENT_USER if scope == "user" else winreg.HKEY_LOCAL_MACHINE


def _run_key(scope: str) -> str:
    return RUN_KEY_32 if scope == "machine32" else RUN_KEY


def _approved_key(scope: str) -> str:
    return APPROVED_KEY_32 if scope == "machine32" else APPROVED_KEY


def _approved(scope: str, name: str) -> bool:
    import winreg

    try:
        with winreg.OpenKey(_hive(scope), _approved_key(scope)) as key:
            value, _ = winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return True  # never switched off
    return not value or value[0] % 2 == 0


def list_startup() -> list[StartupEntry]:
    """Programs in the Run keys: what Task Manager calls start-up apps."""
    if not capabilities.is_windows():
        raise TuneupError("start-up entries can only be managed on Windows")
    import winreg

    entries: list[StartupEntry] = []
    for scope in ("user", "machine", "machine32"):
        try:
            with winreg.OpenKey(_hive(scope), _run_key(scope)) as key:
                values = [winreg.EnumValue(key, i) for i in range(winreg.QueryInfoKey(key)[1])]
        except FileNotFoundError:
            continue
        entries += [StartupEntry(n, str(v), scope, _approved(scope, n)) for n, v, _ in values if n]
    return sorted(entries, key=lambda e: e.name.lower())


def find_startup(query: str, entries: list[StartupEntry]) -> StartupEntry:
    """The one entry a typed name means: exact first, then a unique partial match."""
    q = query.lower()
    hits = [e for e in entries if e.name.lower() == q] or [e for e in entries if q in e.name.lower()]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise TuneupError(f"no start-up entry matches '{query}'")
    raise TuneupError(f"'{query}' matches several: {', '.join(e.name for e in hits)}")


def set_startup(entry: StartupEntry, enabled: bool) -> None:
    """Switch an entry on or off the way Task Manager does; the entry itself stays."""
    import winreg

    # 12 bytes: the flag, then when it was switched off (a FILETIME; zero when on).
    when = 0 if enabled else int((time.time() + 11_644_473_600) * 10_000_000)
    value = bytes([2 if enabled else 3, 0, 0, 0]) + when.to_bytes(8, "little")
    try:
        with winreg.CreateKeyEx(
            _hive(entry.scope), _approved_key(entry.scope), 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, entry.name, 0, winreg.REG_BINARY, value)
    except PermissionError as exc:
        raise TuneupError(f"'{entry.name}' starts for every user: run as administrator") from exc


# ── junk ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class JunkTarget:
    name: str
    path: Path
    #: Files younger than this stay: something may still be using them.
    min_age_days: float


@dataclass(frozen=True)
class JunkReport:
    name: str
    path: str
    files: int
    bytes: int
    #: False when the time budget ran out, so the real total is higher.
    complete: bool = True


def junk_targets() -> list[JunkTarget]:
    home = Path.home()
    found = [JunkTarget("Temporary files", Path(tempfile.gettempdir()), 2)]
    if capabilities.is_windows():
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        windows = Path(os.environ.get("SYSTEMROOT") or r"C:\Windows")
        found += [
            JunkTarget("Windows temporary files", windows / "Temp", 2),
            JunkTarget("Crash dumps", local / "CrashDumps", 7),
            JunkTarget("npm cache", local / "npm-cache" / "_cacache", 0),
            JunkTarget("pip cache", local / "pip" / "cache", 0),
        ]
    else:
        pip = home / ("Library/Caches/pip" if capabilities.is_macos() else ".cache/pip")
        found += [
            JunkTarget("npm cache", home / ".npm" / "_cacache", 0),
            JunkTarget("pip cache", pip, 0),
        ]
    return [t for t in found if t.path.is_dir() and not _is_link(t.path)]


def _is_link(path: Path) -> bool:
    """A symlink or a Windows junction: its files live somewhere else."""
    try:
        info = path.lstat()
    except OSError:
        return True
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


def _old_files(target: JunkTarget) -> Iterator[tuple[Path, int]]:
    cutoff = time.time() - target.min_age_days * 86_400
    for folder, dirs, files in os.walk(target.path):
        base = Path(folder)
        dirs[:] = [d for d in dirs if not _is_link(base / d)]
        for name in files:
            file = base / name
            try:
                info = file.lstat()
            except OSError:
                continue
            if not _is_link(file) and (target.min_age_days == 0 or info.st_mtime < cutoff):
                yield file, info.st_size


def measure_junk(target: JunkTarget, budget: float | None = None) -> JunkReport:
    """Count what a clean would delete, for at most *budget* seconds."""
    stop = None if budget is None else time.monotonic() + budget
    files = total = 0
    for _, size in _old_files(target):
        files, total = files + 1, total + size
        if stop is not None and time.monotonic() > stop:
            return JunkReport(target.name, str(target.path), files, total, complete=False)
    return JunkReport(target.name, str(target.path), files, total)


def clean_junk(target: JunkTarget) -> JunkReport:
    """Delete what :func:`measure_junk` counted. Files in use are skipped, not forced."""
    files = freed = 0
    for file, size in _old_files(target):
        try:
            file.unlink()
        except OSError:
            continue
        files, freed = files + 1, freed + size
    return JunkReport(target.name, str(target.path), files, freed)


# ── overview ─────────────────────────────────────────────────────────────────


def health() -> dict[str, float]:
    """Memory, disk and uptime: the three numbers that explain a slow PC."""
    import psutil

    memory = psutil.virtual_memory()
    disk = psutil.disk_usage(Path.home().anchor or "/")
    return {
        "memory_free": memory.available,
        "memory_total": memory.total,
        "disk_free": disk.free,
        "disk_total": disk.total,
        "uptime_days": round((time.time() - psutil.boot_time()) / 86_400, 1),
    }


def parse_tasklist(text: str) -> list[tuple[str, int]]:
    """``(program, bytes)`` from ``tasklist /fo csv``; digits only, so any locale works."""
    rows = [row for row in csv.reader(text.splitlines()) if len(row) == 5]
    return [(row[0], int(re.sub(r"\D", "", row[4]) or 0) * 1024) for row in rows]


def _process_memory() -> list[tuple[str, int]]:
    if capabilities.is_windows():
        # psutil re-reads the whole process table for every protected process: measured
        # 47 s with 700 processes, against 1-2 s for one tasklist call.
        return parse_tasklist(_run(["tasklist", "/fo", "csv", "/nh"], 60)[1])
    import psutil

    found = psutil.process_iter(["name", "memory_info"])
    return [(p.info["name"] or "?", p.info["memory_info"].rss) for p in found if p.info["memory_info"]]


def top_memory(limit: int = 5) -> list[tuple[str, int, int]]:
    """``(program, processes, bytes)``, the heaviest first."""
    totals: dict[str, tuple[int, int]] = {}
    for name, used in _process_memory():
        count, total = totals.get(name, (0, 0))
        totals[name] = (count + 1, total + used)
    ranked = sorted(totals.items(), key=lambda kv: kv[1][1], reverse=True)
    return [(name, count, used) for name, (count, used) in ranked[:limit]]
