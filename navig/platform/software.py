"""Uninstall and upgrade Windows programs (``navig software remove`` / ``update``).

Reads the three Uninstall registry hives, picks exactly one program (an ambiguous name
picks nothing), builds its silent uninstall command and runs it. When the uninstaller
fails or is cancelled nothing else is touched.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

# 1605 already gone, 1614 product uninstalled, 1641/3010 done, reboot wanted.
SUCCESS_CODES = frozenset({0, 1605, 1614, 1641, 3010})
_MSI_BUSY = 1618
_GUID = r"\{[0-9A-Fa-f-]{36}\}"


@dataclass
class App:
    name: str
    key_name: str
    hive: str  # "HKLM" or "HKCU"
    key_path: str
    view: int  # registry view flag
    version: str = ""
    publisher: str = ""
    install_location: str = ""
    uninstall: str = ""
    quiet_uninstall: str = ""

    def as_dict(self) -> dict:
        data = asdict(self)
        data.pop("view")
        return data


def installed_apps() -> list[App]:
    """Programs shown in "Installed apps"; system components and updates are left out."""
    import winreg

    base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    roots = (
        ("HKLM", winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
        ("HKLM", winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
        ("HKCU", winreg.HKEY_CURRENT_USER, 0),
    )
    apps: list[App] = []
    seen: set[tuple] = set()
    for hive, root, view in roots:
        try:
            parent = winreg.OpenKey(root, base, 0, winreg.KEY_READ | view)
        except OSError:
            continue
        with parent:
            for index in range(winreg.QueryInfoKey(parent)[0]):
                try:
                    key_name = winreg.EnumKey(parent, index)
                    with winreg.OpenKey(parent, key_name, 0, winreg.KEY_READ | view) as key:
                        values = {}
                        for i in range(winreg.QueryInfoKey(key)[1]):
                            name, value, _ = winreg.EnumValue(key, i)
                            values[name] = value
                except OSError:
                    continue
                title = str(values.get("DisplayName") or "").strip()
                if not title or values.get("SystemComponent") or values.get("ParentKeyName"):
                    continue
                identity = (hive, key_name, title)
                if identity in seen:  # HKCU and shared keys show up in several views
                    continue
                seen.add(identity)
                apps.append(
                    App(
                        name=title,
                        key_name=key_name,
                        hive=hive,
                        key_path=f"{base}\\{key_name}",
                        view=view,
                        version=str(values.get("DisplayVersion") or ""),
                        publisher=str(values.get("Publisher") or ""),
                        install_location=str(values.get("InstallLocation") or "").strip().strip('"'),
                        uninstall=str(values.get("UninstallString") or ""),
                        quiet_uninstall=str(values.get("QuietUninstallString") or ""),
                    )
                )
    return apps


def match(apps: list[App], query: str) -> list[App]:
    """Exact name (case-insensitive) wins; otherwise every name containing *query*."""
    wanted = query.strip().lower()
    if not wanted:
        return []
    exact = [a for a in apps if a.name.lower() == wanted]
    return exact or [a for a in apps if wanted in a.name.lower()]


def uninstall_command(app: App) -> str | None:
    """The quietest command the installer type supports, or ``None``."""
    guid = None
    if re.fullmatch(_GUID, app.key_name) and "msiexec" in app.uninstall.lower():
        guid = app.key_name
    elif "msiexec" in app.uninstall.lower():
        found = re.search(_GUID, app.uninstall)
        guid = found.group(0) if found else None
    if guid:
        return f"msiexec.exe /x {guid} /qn /norestart"
    if app.quiet_uninstall:
        return app.quiet_uninstall
    cmd = app.uninstall.strip()
    if not cmd:
        return None
    if re.search(r"unins\d+\.exe", cmd, re.I):  # Inno Setup
        return f"{cmd} /VERYSILENT /NORESTART /SUPPRESSMSGBOXES"
    if re.search(r"\\update\.exe", cmd, re.I):  # Squirrel
        if "--uninstall" not in cmd:
            cmd += " --uninstall"
        if not re.search(r"\s-s\b", cmd):
            cmd += " -s"
        return cmd
    if re.search(r"uninst", cmd, re.I):  # NSIS
        return f"{cmd} /S"
    return cmd


def run_uninstaller(command: str, *, timeout: int = 300, attempts: int = 5) -> int | None:
    """Exit code, or ``None`` on timeout. Retries while Windows Installer is busy."""
    code = _MSI_BUSY
    for attempt in range(attempts):
        try:
            code = subprocess.run(
                f'cmd.exe /s /c "{command}"',
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).returncode
        except subprocess.TimeoutExpired:
            return None
        if code != _MSI_BUSY:
            return code
        if attempt + 1 < attempts:
            time.sleep(15)
    return code


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path)).rstrip("\\/")


def shared_reason(folder: str, app: App, apps: list[App]) -> str | None:
    """Why *folder* must not be removed as this program's leftover, or ``None``."""
    target = _norm(folder)
    if len(Path(target).parts) < 3:
        return "too close to the drive root"
    env = os.environ
    home = str(Path.home())
    windows = env.get("SystemRoot", r"C:\Windows")
    if target == _norm(windows) or target.startswith(_norm(windows) + os.sep):
        return "inside the Windows folder"
    shared = [env.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData",
                                   "CommonProgramFiles", "CommonProgramFiles(x86)",
                                   "APPDATA", "LOCALAPPDATA")]
    shared += [home, os.path.join(home, "Desktop"), os.path.join(home, "Documents"),
               os.path.join(home, "Downloads"), os.path.join(home, "AppData", "LocalLow")]
    if env.get("LOCALAPPDATA"):
        shared.append(os.path.join(env["LOCALAPPDATA"], "Programs"))
    for item in filter(None, shared):
        if _norm(item) == target or _norm(item).startswith(target + os.sep):
            return "a folder shared by the system"
    for other in apps:
        if other.name == app.name or not other.install_location:
            continue
        location = _norm(other.install_location)
        if location == target or location.startswith(target + os.sep):
            return f"also used by {other.name}"
    return None


def still_listed(app: App, *, wait: float = 10.0) -> bool:
    """Some uninstallers return before they finish: poll before deciding."""
    deadline = time.monotonic() + wait
    while True:
        if not any(a.hive == app.hive and a.key_name == app.key_name for a in installed_apps()):
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(1)


def remove(app: App, apps: list[App], *, delete_leftovers: bool = False) -> dict:
    """Run the uninstaller. ``status``: removed, failed, no-uninstaller or still-listed."""
    command = uninstall_command(app)
    result = {"name": app.name, "command": command, "exit_code": None, "notes": []}
    if not command:
        result["status"] = "no-uninstaller"
        return result
    code = run_uninstaller(command)
    result["exit_code"] = code
    if code not in SUCCESS_CODES:
        result["status"] = "failed"
        result["notes"].append(
            "timed out" if code is None else "the uninstaller failed or was cancelled"
        )
        result["notes"].append("folder and registry key left as they are")
        return result
    if still_listed(app):
        result["status"] = "still-listed"
        result["notes"].append("exit code says done but it is still listed; nothing else changed")
        return result
    result["status"] = "removed"
    folder = app.install_location
    if folder and os.path.isdir(folder):
        reason = shared_reason(folder, app, apps)
        if reason:
            result["notes"].append(f"kept {folder}: {reason}")
        elif not delete_leftovers:
            result["notes"].append(f"left {folder} (--delete-leftovers moves it to the trash)")
        else:
            from navig.core.trash import move_to_trash
            from navig.platform.paths import trash_dir

            stamp = time.strftime("%Y%m%d-%H%M%S")
            moved = move_to_trash(Path(folder), trash_dir() / f"software-{stamp}")
            result["notes"].append(
                f"moved {folder} to {moved}" if moved
                else f"could not move {folder} (in use or on another drive); left in place"
            )
    return result


def upgrade_command(name: str | None) -> list[str]:
    cmd = ["winget", "upgrade", "--disable-interactivity"]
    if name:
        return [*cmd, "--name", name]
    return [*cmd, "--all", "--include-unknown"]
