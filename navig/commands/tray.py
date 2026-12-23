"""
NAVIG Tray CLI Commands

Commands for managing the NAVIG system tray launcher on Windows.
The tray app provides a system tray icon for starting/stopping
NAVIG gateway and agent services without keeping a terminal open.
"""

import os
import subprocess
import sys
from pathlib import Path

import typer

from navig.lazy_loader import lazy_import
from navig.platform.paths import config_dir

ch = lazy_import("navig.console_helper")

tray_app = typer.Typer(
    name="tray",
    help="Windows system tray launcher for NAVIG services",
    no_args_is_help=True,
)

# The tray app ships INSIDE the package (navig/desktop/). These used to point at
# <checkout>/scripts/navig_tray.py(w) and <checkout>/scripts/install-tray.ps1 — files
# that no longer exist anywhere and were never in the wheel — so `navig tray start`
# and `navig tray install` failed with "script not found" on every OS and install.
_DESKTOP = Path(__file__).resolve().parent.parent / "desktop"
TRAY_MODULE = "navig.desktop.tray_app"
TRAY_SCRIPT = _DESKTOP / "tray_app.py"
TRAY_PYW = _DESKTOP / "tray_app.pyw"
# Test seam — when ``None`` (the normal state), the resolver below evaluates
# at CALL time so NAVIG_CONFIG_DIR isolation set after import still applies
# (see navig/vault/migrate.py:_legacy_db_path).
LOCK_FILE: Path | None = None


def _lock_file() -> Path:
    return LOCK_FILE if LOCK_FILE is not None else config_dir() / "tray.lock"


INSTALL_SCRIPT = _DESKTOP / "install-tray.ps1"


def _is_tray_running() -> tuple[bool, int | None]:
    """Check if tray app is already running."""
    # "Does *something* hold this number?" is not the question. The lock file outlives the
    # process that wrote it, and the OS reissues PIDs — so an existence check reported the tray
    # as running whenever a stranger inherited the number, which both wedged `tray start`
    # ("already running", unfixable without deleting the file by hand) and pointed `tray stop`'s
    # taskkill /F at that stranger. Ask whether it is still OUR process.
    from navig.daemon.single_instance import pid_from_pidfile  # noqa: PLC0415

    pid = pid_from_pidfile(_lock_file(), cmdline_contains="navig_tray")
    return (pid is not None), pid


@tray_app.command("start")
def tray_start(
    foreground: bool = typer.Option(
        False,
        "--foreground",
        "-f",
        help="Run in foreground (default: background/silent)",
    ),
):
    """
    Launch the NAVIG system tray app.

    Starts a system tray icon that lets you control NAVIG services
    (gateway, agent) from the desktop's status area — the Windows notification
    area, the macOS menu bar, or the Linux status-notifier.

    Examples:
        navig tray start              # Launch in background (silent)
        navig tray start --foreground # Launch with console output
    """
    running, pid = _is_tray_running()
    if running:
        ch.warning(f"NAVIG Tray is already running (PID {pid})")
        return

    if not TRAY_SCRIPT.exists():
        ch.error(f"Tray script not found: {TRAY_SCRIPT}")
        raise typer.Exit(1)

    # A tray is a drawing surface: without a desktop session pystray raises
    # Xlib.error.DisplayNameError('Bad display name ""') from inside Icon creation, and
    # the background launch hides that in /dev/null — so the command used to claim it had
    # launched a tray that never appeared.
    from navig.platform import capabilities

    if not capabilities.has_display():
        ch.error("No desktop session here (DISPLAY and WAYLAND_DISPLAY are both unset)")
        ch.info(
            "The tray needs a graphical login. Use `navig deck` for the web UI, "
            "or `navig gateway status` / the CLI elsewhere on this host."
        )
        raise typer.Exit(1)

    # Check dependencies. ``pystray`` connects to the display while it imports, so this
    # sits after the session check — and catches more than ImportError because the
    # failure mode off a desktop is an Xlib error, not a missing module.
    try:
        import pystray  # noqa: F401
        from PIL import Image  # noqa: F401
    except ImportError as _exc:
        ch.error("Missing dependencies: pystray, Pillow")
        ch.info("Install with: pip install pystray Pillow")
        raise typer.Exit(1) from _exc
    except Exception as _backend_exc:  # noqa: BLE001 — the OS backend refused to start
        ch.error(f"The tray backend could not start here: {_backend_exc}")
        ch.info(
            "On Linux a status-notifier host is required (GNOME needs the "
            "AppIndicator extension); try `navig deck` instead."
        )
        raise typer.Exit(1) from _backend_exc

    python = sys.executable

    if foreground:
        ch.info("Starting NAVIG Tray (foreground)...")
        try:
            subprocess.run([python, "-m", TRAY_MODULE], check=True)
        except KeyboardInterrupt:
            ch.info("Tray stopped")
    else:
        # Windowless on Windows (pythonw); on Linux/macOS a new session so closing
        # the terminal does not take the tray with it.
        popen_kwargs: dict = {}
        launcher = python
        if sys.platform == "win32":
            pythonw = Path(python).parent / "pythonw.exe"
            launcher = str(pythonw) if pythonw.exists() else python
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
        else:
            popen_kwargs["start_new_session"] = True

        subprocess.Popen(
            [launcher, "-m", TRAY_MODULE],
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **popen_kwargs,
        )
        ch.success("NAVIG Tray launched in background")
        where = {
            "windows": "the notification area, near the clock",
            "macos": "the menu bar, top right",
        }.get(capabilities.os_name(), "the status area")
        ch.info(f"Right-click the tray icon in {where} for the menu")


@tray_app.command("stop")
def tray_stop():
    """
    Stop the NAVIG tray app.

    Terminates the running tray process gracefully.

    Example:
        navig tray stop
    """
    running, pid = _is_tray_running()
    if not running:
        ch.warning("NAVIG Tray is not running")
        return

    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, check=True)
        else:
            os.kill(pid, 15)  # SIGTERM

        # Clean up lock file
        try:
            _lock_file().unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        ch.success(f"NAVIG Tray stopped (PID {pid})")
    except Exception as e:
        ch.error(f"Failed to stop tray: {e}")
        raise typer.Exit(1) from e


@tray_app.command("status")
def tray_status(
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
):
    """
    Check if NAVIG tray app is running.

    Example:
        navig tray status
        navig tray status --json
    """
    running, pid = _is_tray_running()

    if json_output:
        ch.emit_json({"running": running, "pid": pid}, indent=None)
        return

    if running:
        ch.success(f"NAVIG Tray is running (PID {pid})")
    else:
        ch.info("NAVIG Tray is not running")
        ch.info("Start with: navig tray start")


@tray_app.command("install")
def tray_install(
    auto_start: bool = typer.Option(
        False, "--auto-start", "-a", help="Enable auto-start with Windows"
    ),
):
    """
    Install NAVIG Tray (desktop shortcut + optional auto-start).

    Creates a desktop shortcut and optionally registers NAVIG Tray
    to start automatically when you log into Windows.

    Examples:
        navig tray install
        navig tray install --auto-start
    """
    if sys.platform != "win32":
        ch.error("Tray install is only supported on Windows")
        raise typer.Exit(1)

    if not INSTALL_SCRIPT.exists():
        ch.error(f"Install script not found: {INSTALL_SCRIPT}")
        raise typer.Exit(1)

    args = ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(INSTALL_SCRIPT)]
    if auto_start:
        args.append("-AutoStart")
    args.extend(["-Python", sys.executable])

    try:
        subprocess.run(args, check=True)
    except subprocess.CalledProcessError as e:
        ch.error(f"Installation failed: {e}")
        raise typer.Exit(1) from e


@tray_app.command("uninstall")
def tray_uninstall():
    """
    Remove NAVIG Tray auto-start and desktop shortcut.

    Example:
        navig tray uninstall
    """
    if sys.platform != "win32":
        ch.error("Tray uninstall is only supported on Windows")
        raise typer.Exit(1)

    # Stop if running
    running, pid = _is_tray_running()
    if running:
        tray_stop()

    # Remove auto-start from the registry.
    #
    # This called `winreg.OpenSubKey`, which is not a function — the real name is
    # `OpenKey`. So it raised AttributeError on EVERY run, the handler below turned
    # that into a warning, and the command then printed "NAVIG Tray uninstalled".
    # The Run entry that `desktop/install-tray.ps1` writes was therefore never once
    # removed: the tray kept launching at boot after the user uninstalled it.
    #
    # The key path and value name come from `desktop/tray_constants.py`, which owns
    # them (install-tray.ps1 writes the same pair). They were re-typed as literals
    # here, so renaming either would have silently orphaned this removal a second
    # time. They are NOT imported from `tray_app`, which pulls in the whole tray
    # runtime — a CLI command should not pay for that.
    from navig.desktop.tray_constants import REGISTRY_KEY, REGISTRY_VALUE

    autostart_removed = True
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, REGISTRY_KEY, 0, winreg.KEY_WRITE
        ) as key:
            try:
                winreg.DeleteValue(key, REGISTRY_VALUE)
                ch.success("Auto-start removed from registry")
            except FileNotFoundError:
                ch.info("Auto-start was not configured")
    except FileNotFoundError:
        # No Run key at all (a fresh profile): no auto-start entry can exist either.
        ch.info("Auto-start was not configured")
    except Exception as e:
        autostart_removed = False
        ch.error(f"Could not remove auto-start from the registry: {e}")

    # Remove desktop shortcut
    shortcut = Path(os.environ.get("USERPROFILE", "")) / "Desktop" / "NAVIG Tray.lnk"
    if shortcut.exists():
        shortcut.unlink()
        ch.success("Desktop shortcut removed")

    # Remove settings file
    settings_file = config_dir() / "tray_settings.json"
    if settings_file.exists():
        settings_file.unlink()
        ch.info("Settings file removed")

    if not autostart_removed:
        # Unlike a partial backup — which still leaves a usable file — a partial
        # uninstall leaves the software RUNNING, and at the next boot it comes back.
        # That is the one thing the user ran this command to stop, so it is a failure
        # and it must say what to do by hand.
        ch.error("NAVIG Tray is NOT fully uninstalled — it will still start at login")
        ch.info(
            f"  Remove it manually: reg delete "
            f'"HKCU\\{REGISTRY_KEY}" /v {REGISTRY_VALUE} /f'
        )
        raise typer.Exit(1)

    ch.success("NAVIG Tray uninstalled")
