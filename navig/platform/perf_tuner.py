"""A short list of Windows speed settings, each one reversible.

Behind ``navig system perf`` and the ``win_perf_tuner`` tool. The first change to a setting
writes down what it was; undoing puts exactly that back, never a guessed "default".

Nothing here touches the look of the desktop beyond three animations, and nothing restarts
Explorer: a change that needs a sign-out or a restart says so.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from navig.platform import capabilities
from navig.platform.tuneup import TuneupError, _run

TARGETS = ("power", "kernel", "gpu", "fx")

#: The plan Windows ships hidden. It cannot be switched on by this id: it is copied first.
ULTIMATE_TEMPLATE = "e9a42b02-d5df-448d-aa00-03f14749eb61"
#: The id our copy gets, so a second run finds it instead of adding one more.
ULTIMATE_COPY = "635f4cac-d42a-47ac-81da-263977fd1f30"

_GUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_MEMORY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management"
_DESKTOP = r"Control Panel\Desktop"

#: Menu, drop-down and list animations in the first byte of UserPreferencesMask.
_ANIMATION_BITS = 0x02 | 0x04 | 0x08


def _without_animations(current: Any) -> Any:
    if not isinstance(current, bytes) or not current:
        return None  # nothing sensible to write
    return bytes([current[0] & ~_ANIMATION_BITS & 0xFF]) + current[1:]


@dataclass(frozen=True)
class Setting:
    """One registry value. ``wanted`` may depend on what is there now."""

    id: str
    target: str
    label: str
    machine: bool
    path: str
    name: str
    kind: str  # REG_DWORD, REG_SZ or REG_BINARY
    wanted: Any | Callable[[Any], Any]
    after: str  # what makes the change visible

    def goal(self, current: Any) -> Any:
        return self.wanted(current) if callable(self.wanted) else self.wanted


SETTINGS = (
    Setting("ntfs_cache", "kernel", "Larger file-system cache", True,
            r"SYSTEM\CurrentControlSet\Control\FileSystem", "NtfsMemoryUsage", "REG_DWORD", 2, "restart"),
    Setting("paging_executive", "kernel", "Windows core stays in memory", True,
            _MEMORY, "DisablePagingExecutive", "REG_DWORD", 1, "restart"),
    Setting("gpu_scheduling", "gpu", "Graphics card schedules its own work", True,
            r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers", "HwSchMode", "REG_DWORD", 2, "restart"),
    Setting("visual_effects", "fx", "Custom visual effects", False,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\VisualEffects", "VisualFXSetting",
            "REG_DWORD", 3, "sign out"),
    Setting("window_animation", "fx", "No minimise animation", False,
            _DESKTOP + r"\WindowMetrics", "MinAnimate", "REG_SZ", "0", "sign out"),
    Setting("menu_animation", "fx", "No menu and list animations", False,
            _DESKTOP, "UserPreferencesMask", "REG_BINARY", _without_animations, "sign out"),
)  # fmt: skip


@dataclass(frozen=True)
class Finding:
    id: str
    target: str
    label: str
    current: Any
    good: bool
    needs_admin: bool
    after: str = ""


@dataclass(frozen=True)
class Change:
    id: str
    target: str
    label: str
    status: str  # changed · already · preview · failed
    detail: str = ""
    after: str = ""


# ── the machine ──────────────────────────────────────────────────────────────


def _hive(setting: Setting):  # noqa: ANN202 — a winreg handle constant
    import winreg

    return winreg.HKEY_LOCAL_MACHINE if setting.machine else winreg.HKEY_CURRENT_USER


def _read(setting: Setting) -> Any:
    """The value now, or None when it was never set."""
    import winreg

    try:
        with winreg.OpenKey(_hive(setting), setting.path) as key:
            return winreg.QueryValueEx(key, setting.name)[0]
    except FileNotFoundError:
        return None


def _write(setting: Setting, value: Any) -> None:
    """Set the value; None removes it."""
    import winreg

    with winreg.CreateKeyEx(_hive(setting), setting.path, 0, winreg.KEY_SET_VALUE) as key:
        if value is not None:
            winreg.SetValueEx(key, setting.name, 0, getattr(winreg, setting.kind), value)
            return
        try:
            winreg.DeleteValue(key, setting.name)
        except FileNotFoundError:
            pass


def _powercfg(*args: str) -> str:
    code, text = _run(["powercfg", *args], 15)
    if code:
        raise TuneupError(text.strip() or f"powercfg {args[0]} failed")
    return text


def _active_plan() -> tuple[str, str]:
    """(id, name) of the power plan in use."""
    text = _powercfg("/getactivescheme")
    found = _GUID.search(text)
    if not found:
        raise TuneupError("Windows did not say which power plan is in use")
    name = re.search(r"\(([^)]+)\)", text[found.end() :])
    return found.group().lower(), name.group(1) if name else ""


def _plans() -> set[str]:
    return {g.lower() for g in _GUID.findall(_powercfg("/list"))}


def _use_ultimate() -> None:
    if ULTIMATE_COPY not in _plans():
        _powercfg("/duplicatescheme", ULTIMATE_TEMPLATE, ULTIMATE_COPY)
    _powercfg("/setactive", ULTIMATE_COPY)


def _is_admin() -> bool:
    from navig.platform.freeze import is_admin

    return is_admin()


# ── what it was before ───────────────────────────────────────────────────────


def _memory_file() -> Path:
    from navig.platform.paths import config_dir

    return config_dir() / "perf" / "windows_before.json"


def _remembered() -> dict[str, Any]:
    """Earlier values by setting id. An unreadable file raises: it is the only way back."""
    from navig.core.json_io import JsonReadError, load_json_for_update

    try:
        return load_json_for_update(_memory_file(), default={})
    except JsonReadError as exc:
        raise TuneupError(f"cannot read the earlier settings: {exc}") from exc


def _remember(values: dict[str, Any]) -> None:
    from navig.core.json_io import atomic_write_json

    atomic_write_json(values, _memory_file())


def _pack(value: Any) -> Any:
    return {"hex": value.hex()} if isinstance(value, bytes) else value


def _unpack(value: Any) -> Any:
    return bytes.fromhex(value["hex"]) if isinstance(value, dict) else value


# ── look, change, undo ───────────────────────────────────────────────────────


def _chosen(target: str) -> tuple[str, ...]:
    if not capabilities.is_windows():
        raise TuneupError("these settings exist on Windows only")
    if target == "all":
        return TARGETS
    if target not in TARGETS:
        raise TuneupError(f"unknown target '{target}': use all, {', '.join(TARGETS)}")
    return (target,)


def scan(target: str = "all") -> list[Finding]:
    """Every setting as it is now. Changes nothing."""
    targets = _chosen(target)
    found: list[Finding] = []
    if "power" in targets:
        plan, name = _active_plan()
        good = plan in (ULTIMATE_COPY, ULTIMATE_TEMPLATE) or "ultimate" in name.lower()
        found.append(
            Finding(
                "power_plan", "power", "Ultimate Performance power plan", name or plan, good, False
            )
        )
    for setting in SETTINGS:
        if setting.target in targets:
            now = _read(setting)
            goal = setting.goal(now)
            good = goal is not None and now == goal
            found.append(
                Finding(
                    setting.id,
                    setting.target,
                    setting.label,
                    now,
                    good,
                    setting.machine,
                    setting.after,
                )
            )
    return found


def _apply_each(steps: Iterable[tuple[Finding, Callable[[], str]]], dry_run: bool) -> list[Change]:
    """Run the steps; one that fails is reported and does not stop the others."""
    admin = _is_admin()
    done: list[Change] = []
    for item, act in steps:
        if dry_run:
            done.append(Change(item.id, item.target, item.label, "preview", after=item.after))
            continue
        if item.needs_admin and not admin:
            done.append(
                Change(
                    item.id,
                    item.target,
                    item.label,
                    "failed",
                    "needs a terminal run as administrator",
                )
            )
            continue
        try:
            detail = act()
        except (OSError, TuneupError) as exc:
            done.append(Change(item.id, item.target, item.label, "failed", str(exc)))
        else:
            done.append(Change(item.id, item.target, item.label, "changed", detail, item.after))
    return done


def apply(target: str = "all", *, dry_run: bool = False) -> list[Change]:
    """Switch the settings on, writing down first what each one was."""
    before = {} if dry_run else _remembered()
    by_id = {s.id: s for s in SETTINGS}

    def switch(item: Finding) -> str:
        setting = by_id.get(item.id)
        if setting and setting.goal(item.current) is None:
            raise TuneupError("Windows has no value here to change")
        first = item.id not in before  # a second run must not record our own value
        if first:
            before[item.id] = _active_plan()[0] if setting is None else _pack(item.current)
            _remember(before)
        try:
            if setting is None:
                _use_ultimate()
            else:
                _write(setting, setting.goal(item.current))
        except (OSError, TuneupError):
            if first:  # nothing changed, so there is nothing to put back later
                del before[item.id]
                _remember(before)
            raise
        return ""

    found = scan(target)
    todo = _apply_each(((f, lambda f=f: switch(f)) for f in found if not f.good), dry_run)
    already = [Change(f.id, f.target, f.label, "already") for f in found if f.good]
    return already + todo


def revert(target: str = "all", *, dry_run: bool = False) -> list[Change]:
    """Put back what :func:`apply` found. A setting it never changed is left alone."""
    before = _remembered()
    by_id = {s.id: s for s in SETTINGS}

    def restore(item: Finding) -> str:
        earlier = before[item.id]
        if item.id in by_id:
            _write(by_id[item.id], _unpack(earlier))
        else:
            _powercfg("/setactive", str(earlier))
        del before[item.id]
        _remember(before)
        return ""

    return _apply_each(
        ((f, lambda f=f: restore(f)) for f in scan(target) if f.id in before), dry_run
    )
