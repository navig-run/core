"""
NAVIG Service CLI Commands

Manage NAVIG as a persistent background service.

Commands:
    navig service install   — Install as Windows service / scheduled task
    navig service start     — Start the daemon
    navig service stop      — Stop the daemon
    navig service restart   — Restart the daemon
    navig service status    — Show daemon and child process status
    navig service uninstall — Remove the service
    navig service logs      — Tail daemon logs
    navig service config    — Show/edit daemon configuration
"""

from __future__ import annotations

import os
import sys
import textwrap

import typer

from navig.lazy_loader import lazy_import
from navig.platform.paths import log_dir as _log_dir

ch = lazy_import("navig.console_helper")


def _stdin_is_tty() -> bool:
    """Is a human at the keyboard? False under `pythonw` (the scheduled tasks, the
    tray), where ``sys.stdin`` is None and ``sys.stdin.isatty()`` raises
    AttributeError — which used to turn the "retry elevated?" prompt on a failed
    stop into a traceback in restart.log."""
    stream = sys.stdin
    try:
        return bool(stream is not None and stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _stop_failure_message() -> str:
    """Why the last daemon stop failed, in words the operator can act on. Reads the
    reason NavigDaemon recorded (e.g. an elevation mismatch); falls back to a manual
    force-kill hint when none was set."""
    from navig.daemon.supervisor import NavigDaemon

    reason = getattr(NavigDaemon, "_last_stop_error", None)
    if reason:
        return reason
    pid = None
    try:
        pid = NavigDaemon.read_pid()
    except Exception:  # noqa: BLE001
        pass
    if pid is not None:
        hint = f"taskkill /F /PID {pid} /T" if sys.platform == "win32" else f"kill -9 {pid}"
        return f"pid {pid} would not stop. Try:  {hint}"
    return "the daemon would not stop."


def _is_elevated() -> bool:
    """True when this process can stop an elevated daemon — admin on Windows, root on POSIX."""
    if sys.platform == "win32":
        try:
            import ctypes  # noqa: PLC0415

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:  # noqa: BLE001
            return False
    try:
        return os.geteuid() == 0  # type: ignore[attr-defined]
    except AttributeError:
        return False


def _process_is_elevated(pid: int | None) -> bool | None:
    """True/False if process *pid* runs at High(+) integrity, or None when it can't be
    determined (non-Windows, no such process, or the probe failed) — never guess. Used
    only to PROACTIVELY warn; a None simply shows nothing."""
    if sys.platform != "win32" or not pid:
        return None
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        TOKEN_QUERY = 0x0008
        TOKEN_INTEGRITY_LEVEL = 25
        SECURITY_MANDATORY_HIGH_RID = 0x3000
        k32 = ctypes.windll.kernel32
        a32 = ctypes.windll.advapi32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return None
        try:
            tok = wintypes.HANDLE()
            if not a32.OpenProcessToken(h, TOKEN_QUERY, ctypes.byref(tok)):
                return None
            try:
                size = wintypes.DWORD(0)
                a32.GetTokenInformation(tok, TOKEN_INTEGRITY_LEVEL, None, 0, ctypes.byref(size))
                if not size.value:
                    return None
                buf = ctypes.create_string_buffer(size.value)
                if not a32.GetTokenInformation(
                    tok, TOKEN_INTEGRITY_LEVEL, buf, size.value, ctypes.byref(size)
                ):
                    return None
                # TOKEN_MANDATORY_LABEL.Label.Sid — a pointer at the start of the buffer.
                sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents.value
                if not sid_ptr:
                    return None
                # SID: byte 1 = SubAuthorityCount; SubAuthority[] (DWORDs) start at byte 8.
                sub_count = ctypes.c_ubyte.from_address(sid_ptr + 1).value
                if not sub_count:
                    return None
                rid = wintypes.DWORD.from_address(sid_ptr + 8 + 4 * (sub_count - 1)).value
                return rid >= SECURITY_MANDATORY_HIGH_RID
            finally:
                k32.CloseHandle(tok)
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        return None


def _relaunch_elevated(sub_args: list[str]) -> int | None:
    """Relaunch ``navig <sub_args>`` with elevated privileges — a UAC prompt on
    Windows, ``sudo`` on POSIX — and return the child's exit code. None means the
    elevation was cancelled or couldn't be launched. Call only when NOT elevated;
    the child, being elevated, skips its own relaunch (no loop)."""
    if sys.platform != "win32":
        # POSIX: hand off to sudo (replaces this process; prompts in-terminal).
        try:
            os.execvp("sudo", ["sudo", sys.executable, "-m", "navig", *sub_args])
        except (FileNotFoundError, OSError):
            return None
        return None  # unreachable — execvp replaced the process

    import ctypes  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    class _SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("fMask", ctypes.c_ulong),
            ("hwnd", wintypes.HWND),
            ("lpVerb", wintypes.LPCWSTR),
            ("lpFile", wintypes.LPCWSTR),
            ("lpParameters", wintypes.LPCWSTR),
            ("lpDirectory", wintypes.LPCWSTR),
            ("nShow", ctypes.c_int),
            ("hInstApp", wintypes.HINSTANCE),
            ("lpIDList", ctypes.c_void_p),
            ("lpClass", wintypes.LPCWSTR),
            ("hkeyClass", wintypes.HKEY),
            ("dwHotKey", wintypes.DWORD),
            ("hIcon", wintypes.HANDLE),
            ("hProcess", wintypes.HANDLE),
        ]

    SEE_MASK_NOCLOSEPROCESS = 0x00000040
    SEE_MASK_NO_CONSOLE = 0x00008000
    SW_HIDE = 0
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NO_CONSOLE
    sei.lpVerb = "runas"  # the UAC verb
    sei.lpFile = sys.executable
    sei.lpParameters = subprocess.list2cmdline(["-m", "navig", *sub_args])
    sei.nShow = SW_HIDE
    try:
        ok = ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei))
    except Exception:  # noqa: BLE001
        return None
    if not ok or not sei.hProcess:
        return None  # UAC declined or launch failed
    try:
        ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 0xFFFFFFFF)  # INFINITE
        code = wintypes.DWORD()
        ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        ctypes.windll.kernel32.CloseHandle(sei.hProcess)


def _report_elevated_and_exit(code: int | None, past: str) -> None:
    """Report an elevated relaunch's outcome (the child runs hidden) and raise the
    matching Exit. *past* is the past-tense verb, e.g. "restarted"."""
    if code is None:
        ch.error("Elevation was cancelled or unavailable.")
        raise typer.Exit(1)
    if code == 0:
        ch.success(f"Daemon {past} (elevated).")
    else:
        ch.error("The elevated action failed. Check:  navig service logs")
    raise typer.Exit(code)


def _spawn_stop_watchdog(duration: int = 30) -> None:
    """Launch a detached process that kills new daemon spawns for *duration* seconds.

    The watchdog is written to a temporary ``.py`` file in the daemon directory
    (``~/.navig/daemon/navig_wdog_XXXX.py``) so that its command line is
    ``pythonw.exe /path/to/navig_wdog_XXXX.py`` — it does NOT contain the
    string ``navig.daemon``.  Earlier versions used ``python -c "...navig.daemon..."``
    which caused the watchdog to match its own ``*navig.daemon*`` kill-pattern
    inside :meth:`NavigDaemon._kill_orphan_daemons` and immediately self-destruct
    on the first 0.2 s tick.

    The watchdog reads the deadline timestamp written by :func:`set_watchdog_deadline`
    and loops, killing orphans every 0.2 s, until the deadline expires or the file
    is deleted (which :func:`service_start` does when the user deliberately restarts).
    """
    import subprocess  # noqa: PLC0415
    import tempfile  # noqa: PLC0415

    navig_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from navig.daemon.service_manager import daemon_dir  # noqa: PLC0415

    deadline_file_str = str(daemon_dir() / "stop_watchdog_deadline")
    script = textwrap.dedent(f"""\
        # navig stop-watchdog: kills orphan daemon processes until deadline.
        # Launched as:  pythonw.exe <this_file>  -- no 'navig.daemon' in cmdline.
        import sys, time, os
        from pathlib import Path
        sys.path.insert(0, {navig_root!r})
        deadline_file = Path({deadline_file_str!r})
        try:
            deadline = float(deadline_file.read_text(encoding='utf-8').strip())
        except Exception:
            sys.exit(0)
        try:
            from navig.daemon.supervisor import NavigDaemon
        except Exception:
            sys.exit(0)
        while time.time() < deadline:
            if not deadline_file.exists():
                break
            NavigDaemon._kill_orphan_daemons()
            # Re-check after the kill call — service_start may have cleared the
            # deadline while _kill_orphan_daemons() was running (WMI query can
            # take several seconds).  This prevents a kill that was in-flight
            # at the moment of the deadline clear from racing the new daemon.
            if not deadline_file.exists():
                break
            time.sleep(0.2)
        try:
            os.unlink(__file__)
        except Exception:
            pass
    """)

    try:
        daemon_dir().mkdir(parents=True, exist_ok=True)
        tmp = tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".py",
            prefix="navig_wdog_",
            dir=str(daemon_dir()),
            delete=False,
            encoding="utf-8",
        )
        tmp.write(script)
        tmp.flush()
        tmp.close()
        watchdog_path = tmp.name
    except Exception:  # noqa: BLE001
        return  # can't write temp file — skip watchdog silently

    flags = 0
    if sys.platform == "win32":
        flags = (  # type: ignore[attr-defined]
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    from navig.daemon.service_manager import _pythonw_exe  # noqa: PLC0415

    try:
        subprocess.Popen(
            [_pythonw_exe(), watchdog_path],
            close_fds=True,
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:  # noqa: BLE001
        pass  # watchdog is best-effort; never block the stop path


service_app = typer.Typer(
    name="service",
    help="Manage NAVIG as a persistent background service (daemon)",
    no_args_is_help=True,
)


# =========================================================================
# install
# =========================================================================
def _resolved_daemon_components(
    cfg: dict,
    *,
    bot: bool | None,
    gateway: bool | None,
    scheduler: bool | None,
    health_port: int | None,
) -> dict:
    """Apply only the components the operator actually named on the command line.

    `navig service install` is not only a first-time installer: `navig service
    status` prints it as the FIX for an unhealthy autostart task, so it is run on
    working installs. It used to write `cfg[...] = <flag>` for every component
    unconditionally, and the flags default to off -- so re-registering a task to
    repair its trigger silently set `gateway: false`.

    That is not cosmetic. The gateway is what holds the Lighthouse uplink, so the
    next time the daemon started from the task it came up with the Telegram bot and
    NO uplink: the edge answered `503 x-navig-brain: offline`, the Deck could not
    reach the brain, and `navig service status` cheerfully reported "Daemon is
    RUNNING". Measured on the operator's machine 2026-09-04 after exactly that
    sequence -- and the repair advice is what triggered it.

    An unspecified flag now keeps whatever is on disk; only a first install falls
    back to the documented defaults.
    """
    from navig.daemon.entry import DEFAULT_DAEMON_CONFIG  # noqa: PLC0415

    def _pick(key: str, given, default):
        if given is not None:
            return given
        if key in cfg:
            return cfg[key]
        return default

    cfg["telegram_bot"] = _pick(
        "telegram_bot", bot, DEFAULT_DAEMON_CONFIG.get("telegram_bot", True)
    )
    cfg["gateway"] = _pick("gateway", gateway, DEFAULT_DAEMON_CONFIG.get("gateway", False))
    # `scheduler` is DEPRECATED and read by nothing: cron runs gateway-attached
    # (NavigGateway._start_cron), and the supervised scheduler child was a
    # no-op (python -m navig.scheduler.cron_service had no runner). The key is
    # still written so existing configs, flags (`--scheduler`) and tests keep
    # round-tripping unchanged — entry.py simply ignores it.
    cfg["scheduler"] = _pick("scheduler", scheduler, DEFAULT_DAEMON_CONFIG.get("scheduler", False))
    cfg["health_port"] = _pick(
        "health_port", health_port, DEFAULT_DAEMON_CONFIG.get("health_port", 0)
    )
    return cfg


@service_app.command("install")
def service_install(
    method: str | None = typer.Option(
        None,
        "--method",
        "-m",
        help="Installation method: 'systemd' (Linux), 'nssm' (Windows service), or 'task' (Task Scheduler). Auto-detected if omitted.",
    ),
    no_start: bool = typer.Option(
        False,
        "--no-start",
        help="Install but don't start the daemon yet",
    ),
    # These default to None = "not specified", NOT to a value. `service install`
    # is also the documented REPAIR for an unhealthy autostart task, so operators
    # re-run it on a working install -- and it used to rewrite every one of these
    # from the flag defaults, silently turning OFF whatever they had enabled.
    # See _resolved_daemon_components().
    bot: bool | None = typer.Option(
        None,
        "--bot/--no-bot",
        help="Include Telegram bot [default: keep current; on for a fresh install]",
    ),
    gateway: bool | None = typer.Option(
        None, "--gateway/--no-gateway", help="Include gateway server [default: keep current]"
    ),
    scheduler: bool | None = typer.Option(
        None,
        "--scheduler/--no-scheduler",
        help="[deprecated, ignored] cron runs inside the gateway; kept for compatibility",
    ),
    health_port: int | None = typer.Option(
        None, "--health-port", help="TCP health-check port (0 = disabled)"
    ),
):
    """
    Install NAVIG daemon as a persistent service.

    Automatically picks the best method for the current platform:
      Linux:   systemd user service (or system-wide if root)
      Windows: NSSM (if installed + admin), else Task Scheduler

    Examples:
        navig service install
        navig service install --method systemd
        navig service install --method task
        navig service install --method nssm
        navig service install --gateway
    """
    # Save config
    import json

    from navig.core.yaml_io import atomic_write_text, read_text_retrying
    from navig.daemon import service_manager as sm
    from navig.daemon.entry import DEFAULT_DAEMON_CONFIG, save_default_config

    config_path = save_default_config()
    # A FAILED READ must never become a destructive WRITE. `save_default_config()`
    # above already distinguishes "genuinely corrupt" (repair) from "unreadable
    # right now" (leave it alone) — this read has to agree with it. Falling back to
    # DEFAULT_DAEMON_CONFIG here hands `_resolved_daemon_components` a config with no
    # `gateway` key, so it writes `gateway: false` and the next daemon start comes up
    # with the Telegram bot and NO Lighthouse uplink: the edge answers 503 for every
    # webhook (Stripe sales, the cloud Deck, edge-routed Telegram) while
    # `navig service status` still says RUNNING. Measured on the operator's machine —
    # config rewritten 2026-10-19 22:55, no `Registered gateway` after 2026-10-18
    # 13:04, discovered by POSTing to the real edge. Refuse instead: nothing is
    # written, and the operator retries once the transient lock clears.
    try:
        cfg = json.loads(read_text_retrying(config_path))
    except json.JSONDecodeError:
        # Corrupt, not torn: writes here are atomic (temp + os.replace), so this is
        # the same "repair to defaults" policy entry._load_config applies at boot.
        cfg = DEFAULT_DAEMON_CONFIG.copy()
    except OSError as exc:
        ch.error(
            f"Cannot read {config_path} right now ({exc}) — nothing was written.",
            "Another process is holding the file; retry in a moment.",
        )
        raise typer.Exit(1) from exc
    if not isinstance(cfg, dict):
        cfg = DEFAULT_DAEMON_CONFIG.copy()
    cfg = _resolved_daemon_components(
        cfg, bot=bot, gateway=gateway, scheduler=scheduler, health_port=health_port
    )
    # Report what the daemon will actually start: it reads these keys with
    # `_as_bool`, so a preserved string "false" is OFF, not truthy.
    from navig.daemon.entry import _as_bool

    bot = _as_bool(cfg["telegram_bot"], True)
    gateway = _as_bool(cfg["gateway"], False)
    tmp_path = config_path.with_suffix(config_path.suffix + ".tmp")
    atomic_write_text(tmp_path, json.dumps(cfg, indent=2))
    os.replace(tmp_path, config_path)

    if scheduler is not None:
        # Explicitly requested a removed feature — say so instead of silently
        # writing a key nothing reads (cron runs inside the gateway).
        ch.warning(
            "--scheduler is deprecated and ignored — cron runs inside the gateway "
            "(NavigGateway starts it on gateway boot)."
        )

    ch.info("Installing NAVIG daemon...")
    chosen = method or sm.detect_best_method()
    ch.console.print(f"  Method: {chosen.upper()}")
    ch.console.print(f"  Bot: {'yes' if bot else 'no'}")
    ch.console.print(f"  Gateway: {'yes' if gateway else 'no'}")
    ch.console.print()

    ok, msg = sm.install(method=chosen, start_now=not no_start)
    if ok:
        ch.success(msg)
        ch.console.print()
        ch.info("Manage with:")
        ch.console.print("  navig service status")
        ch.console.print("  navig service stop")
        ch.console.print("  navig service logs")
    else:
        ch.error(msg)
        # Offer the no-admin method only when another method failed — the task method is
        # the no-admin method, so suggesting it after it failed was circular.
        if chosen != "task" and ("admin" in msg.lower() or "nssm" in msg.lower()):
            ch.console.print()
            ch.info("Tip: Use --method task to install without admin privileges")
            ch.console.print("  navig service install --method task")
        raise typer.Exit(1)


def _spawn_daemon_direct() -> None:
    """The fallback launch: ``pythonw -m navig.daemon.entry`` detached from this CLI."""
    import subprocess

    from navig.daemon.service_manager import _pythonw_exe

    cmd = [_pythonw_exe(), "-m", "navig.daemon.entry"]
    if sys.platform == "win32":
        # pythonw.exe — completely invisible, no console window
        subprocess.Popen(
            cmd,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


#: How long a launch waits for the daemon's pid file. The boot sweep alone is a
#: WMI enumeration (10–20 s measured on the operator's machine); 45 s leaves room
#: for a loaded one. A daemon that has not written its pid in 45 s is not coming.
_TASK_BOOT_WAIT_S = 45


def _wait_for_daemon(daemon: object, *, attempts: int = 10, interval: float = 1.0) -> bool:
    """Poll for the pid file instead of a fixed sleep — on a slow Windows machine
    the daemon may need several seconds to write it, and a fixed 2 s wait used to
    report failure for a daemon that came up a moment later."""
    import time

    for _ in range(attempts):
        time.sleep(interval)
        if daemon.is_running():  # type: ignore[attr-defined]
            return True
    return False


def _launch_daemon(daemon: object) -> tuple[bool, str]:
    """Start the daemon and wait for it. Returns ``(started, how)``.

    On Windows, THROUGH the scheduled task first. A daemon Popen'd from this CLI
    has no living parent the moment the CLI exits — the exact shape of an orphan —
    and the operator's hourly process sweep killed precisely that, twice on
    2026-09-14 (`KILL pythonw.exe 118488 ppid=62344 gone`), while the login-boot
    daemon, whose parent is the Task Scheduler service, survived 147 sweeps. The
    task-launched daemon also carries the task's env, working directory and
    RestartOnFailure: the boot-time shape from every launch path. The task must
    already be enabled (callers re-enable after a stop); with
    ``MultipleInstances=IgnoreNew`` a `/run` can be silently ignored, so the
    daemon is CONFIRMED before this returns — and if it did not come up, or the
    task is not installed, the direct spawn is the fallback, exactly as before.
    """
    from navig.daemon.service_manager import task_scheduler_run

    if sys.platform == "win32":
        res = task_scheduler_run()
        if isinstance(res, tuple) and res and res[0]:
            # A booting daemon sweeps stale generations BEFORE it writes its pid
            # file, and that sweep is a WMI enumeration — 10–20 s measured here.
            # A 10 s wait declared the task launch dead while it was still
            # booting, spawned a direct competitor, and the competitor killed
            # it (2026-09-21). Wait for a boot that sweeps.
            if _wait_for_daemon(daemon, attempts=_TASK_BOOT_WAIT_S):
                return True, "scheduled task"
            # Still nothing after that — but is a supervisor of ours visibly
            # booting? Then the last thing to do is start a second one.
            booting = getattr(daemon, "booting_supervisor_pids", lambda: [])()
            if booting:
                ch.info(
                    f"A daemon (pid={booting[0][0]}) is still booting — waiting for it "
                    "rather than starting a second one"
                )
                if _wait_for_daemon(daemon, attempts=_TASK_BOOT_WAIT_S):
                    return True, "scheduled task"
            ch.warning(
                "The scheduled task was told to run but no daemon appeared — "
                "falling back to a direct spawn"
            )
    if sys.platform.startswith("linux"):
        from navig.daemon.service_manager import supervising_systemd_unit, systemd_unit_action

        found = supervising_systemd_unit()
        if found:
            unit, user_scope = found
            # No direct-spawn fallback here: a daemon started beside the unit is one
            # systemd does not supervise, and it would fight the unit's next start.
            ok, msg = systemd_unit_action(unit, "start", user=user_scope)
            if not ok:
                ch.warning(f"systemd did not start {unit}: {msg}")
                return False, f"systemd ({unit})"
            return _wait_for_daemon(daemon, attempts=_TASK_BOOT_WAIT_S), f"systemd ({unit})"
    if sys.platform == "darwin":
        from navig.daemon.service_manager import launchd_installed, launchd_start

        if launchd_installed():
            # Through launchd, so the started daemon is the one it owns and
            # crash-restarts — a stop leaves the agent loaded but not running.
            ok, msg = launchd_start()
            if ok:
                return _wait_for_daemon(daemon, attempts=_TASK_BOOT_WAIT_S), "launchd"
            ch.warning(f"launchd did not start the agent: {msg} — falling back to a direct spawn")
    _spawn_daemon_direct()
    return _wait_for_daemon(daemon, attempts=_TASK_BOOT_WAIT_S), "direct spawn"


# =========================================================================
# start (foreground or signal running daemon)
# =========================================================================


def _tail_service_logs() -> None:
    """Tail daemon.log and debug.log simultaneously until Ctrl+C."""
    import threading
    import time
    from pathlib import Path

    from navig.platform.paths import debug_log_path

    log_dir = _log_dir()

    # The gateway log is debug_log_path() — i.e. log_dir()/debug.log. This used to read
    # `Path.home()/".navig"/"debug.log"`, which the logger never writes to; _follow() then
    # touch()ed that path into existence, so the tail silently streamed an empty file
    # forever while the real log grew elsewhere.
    files = {
        "daemon ": log_dir / "daemon.log",
        "gateway": debug_log_path(),
    }

    # Wait up to 5 s for at least one log file to appear
    for _ in range(25):
        if any(p.exists() for p in files.values()):
            break
        time.sleep(0.2)

    ch.info("Streaming logs (Ctrl+C to stop)...")
    ch.dim("  " + "  |  ".join(f"{label}: {path}" for label, path in files.items()))
    ch.console.print()

    stop_event = threading.Event()

    def _follow(label: str, path: Path) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
            with open(path, encoding="utf-8", errors="replace") as fh:
                fh.seek(0, 2)  # start at end — only new lines
                while not stop_event.is_set():
                    line = fh.readline()
                    if line:
                        print(f"[{label}] {line.rstrip()}", flush=True)
                    else:
                        time.sleep(0.25)
        except Exception:
            pass

    threads = [
        threading.Thread(target=_follow, args=(label, path), daemon=True)
        for label, path in files.items()
    ]
    for t in threads:
        t.start()

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        stop_event.set()
        ch.dim("Log streaming stopped.")


def _autostart_optout_path():
    """Where the operator's deliberate autostart opt-out lives.

    Next to ``stop_requested``, so one directory holds every "do not start this"
    decision a human made on purpose. While it exists, a start path may start the
    daemon it was asked for but must not re-arm autostart: on 2026-10-22 that silent
    re-arm turned a deliberate client machine into a second brain within one minute.
    """
    from pathlib import Path

    from navig.daemon.supervisor import _daemon_dir

    return Path(_daemon_dir()) / "autostart_optout"


def _brain_link_path():
    """Where the NAVIG OS app records that this install is a client of a remote brain.

    Delegates to :mod:`navig.brain.link` — the same file, read by the same code that routes
    MCP data. Two readers of one credential is how the start guard and the data path end up
    disagreeing about whether this machine is a client.
    """
    from navig.brain.link import brain_link_path  # noqa: PLC0415

    return brain_link_path()


def _read_brain_link():
    """The brain link, None when absent, or ``{"__corrupt__": True}`` when unreadable.

    Absent and unreadable are different answers: absent means "this install is (or may
    become) the brain"; unreadable means "cannot tell", and must never block a start.
    """
    from navig.brain.link import read_brain_link_state  # noqa: PLC0415

    # Pass the path explicitly rather than letting the module default it: `_brain_link_path`
    # stays the one seam a caller (or a test) can redirect.
    return read_brain_link_state(_brain_link_path()).as_link_dict()


def _client_brain_refusal(link, force: bool) -> str | None:
    """Why this install must NOT start a local brain, or None when it may.

    A brain-link file says "my brain lives elsewhere". Starting a local daemon from here
    creates a second NAVIG authority holding the same deck key — the 2026-10-22 state, in
    which both hosts answered /health with "canonical": true and the operator could not
    tell which one the Telegram bot belonged to. Doctor reports that contradiction; this
    refuses to create it. ``force=True`` is the operator saying "I mean it".
    """
    if force:
        return None
    if isinstance(link, dict) and link.get("__corrupt__"):
        return None
    if not link:
        return None
    name = link.get("brainName") or "a remote brain"
    return (
        f"This install is a CLIENT of {name} (brain-link.json), so starting a local daemon "
        "would create a SECOND NAVIG authority with the same deck key. Nothing was started. "
        f"Use `navig service start --force` if you really mean to run a brain here, or "
        f"remove {_brain_link_path()} to unlink this client."
    )


def _autostart_enable_guarded() -> bool:
    """Enable the autostart task UNLESS the operator opted out. The one enable gate.

    Independent audit 2026-10-22: gating only `_ensure_autostart_enabled` left three
    direct `task_scheduler_enable()` calls — `service start`'s launch path, and
    `service restart` twice — which re-armed a client's autostart past the marker.
    Every enable path goes through here now, so the opt-out cannot be bypassed by
    choosing a different verb.
    """
    optout = _autostart_optout_path()
    if optout.exists():
        return False
    try:
        from navig.daemon.service_manager import task_scheduler_enable  # noqa: PLC0415

        task_scheduler_enable()
        return True
    except Exception:  # noqa: BLE001 — never block a start on a repair probe
        return False


def _enforce_start_preconditions(force: bool) -> None:
    """Refuse to start a brain on an install that is a client. Shared by start AND restart.

    The audit found the refusal wired only into `service start`; `service restart` is
    reachable as `navig gateway restart` and would have created the same second authority.
    """
    refusal = _client_brain_refusal(_read_brain_link(), force)
    if refusal is not None:
        ch.error(refusal)
        raise typer.Exit(1)


def _ensure_autostart_enabled() -> None:
    """Re-enable the autostart task when it is installed but DISABLED.

    Acts ONLY on a definite "disabled". "Not installed" and "could not read the
    task" are owned by `navig service status`, the surface whose job is health;
    warning about them from a start path would nag on every launch of a machine
    that deliberately never installed the task.
    """
    if sys.platform != "win32":
        return
    optout = _autostart_optout_path()
    if optout.exists():
        ch.warning(
            f"Autostart left DISABLED on purpose - opt-out marker at {optout}. "
            "Remove that file to let a start re-enable it."
        )
        return
    try:
        from navig.daemon.service_manager import (  # noqa: PLC0415
            task_scheduler_enable,
            task_scheduler_enabled_state,
        )

        enabled, installed, _detail = task_scheduler_enabled_state()
        if installed is True:
            # An install that predates the on-demand restart task keeps the
            # deck's Restart refusing (correctly) until someone re-runs
            # `service install`. Register it here instead: `start` is the one
            # command every install runs. Silent when present.
            from navig.daemon.service_manager import (  # noqa: PLC0415
                task_scheduler_ensure_restart_task,
            )

            ok_r, msg_r = task_scheduler_ensure_restart_task()
            if ok_r and "registered" in msg_r:
                ch.success(msg_r)
        if enabled is not False:
            return
        ok, msg = task_scheduler_enable()
        if ok:
            ch.success("Autostart was DISABLED - re-enabled; it will start the daemon at logon")
        else:
            ch.warning(
                f"Autostart is DISABLED and could not be re-enabled: {msg} - "
                "re-register it with: navig service install"
            )
    except Exception as exc:  # noqa: BLE001 - a repair probe must never block a start
        ch.warning(f"Could not verify the autostart task: {exc}")


@service_app.command("start")
def service_start(
    foreground: bool = typer.Option(
        False,
        "--foreground",
        "-f",
        help="Run in foreground (blocks terminal)",
    ),
    logs: bool = typer.Option(
        False,
        "--logs",
        "-l",
        help="Stream daemon + gateway logs to stdout after starting (Ctrl+C to stop tailing)",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Start even though this install is a CLIENT of a remote brain (creates a second authority)",
    ),
):
    """
    Start the NAVIG daemon.

    Without --foreground, starts the daemon as a background process.
    With --foreground, blocks the terminal (useful for debugging).

    Examples:
        navig service start
        navig service start --foreground
        navig service start --logs
    """
    from navig.daemon.supervisor import NavigDaemon
    from navig.move.marker import moved_message, read_moved

    refusal = _client_brain_refusal(_read_brain_link(), force)
    if refusal is not None:
        ch.error(refusal)
        raise typer.Exit(1)

    if read_moved() is not None:
        ch.error(moved_message())
        raise typer.Exit(1)

    if NavigDaemon.is_running():
        pid = NavigDaemon.read_pid()
        ch.info(f"Daemon already running (pid={pid})")
        # A RUNNING daemon does not mean autostart survives a reboot. `navig
        # service stop` DISABLES the scheduled task, and starting the daemon by
        # any other route afterwards (`navig gateway start`, the supervisor, a
        # manual launch) leaves it disabled. `navig service status` tells the
        # operator to run THIS command to re-enable it -- so returning here made
        # that printed advice a silent no-op, and the machine kept looking
        # healthy while having no autostart at all.
        #
        # The stop guards must go too, or the repair is a lie: a daemon started by
        # another route after `service stop` leaves `stop_requested` set, every
        # scheduled boot then exits at entry.py's stop-intent guard, and a live
        # watchdog deadline can kill the daemon observed here. Same rule as the
        # not-running path: only an interactive caller may lift a deliberate stop.
        from navig.daemon.service_manager import (
            clear_stop_flag,
            clear_watchdog_deadline,
            stop_flag_is_set,
        )

        if stop_flag_is_set() and not _stdin_is_tty():
            ch.warning(
                "Daemon was stopped by user intent — autostart left as it is. "
                "To re-enable it interactively run:  navig service start"
            )
        else:
            if stop_flag_is_set():
                clear_watchdog_deadline()
                clear_stop_flag()
            _ensure_autostart_enabled()
        if logs:
            _tail_service_logs()
        return

    if foreground:
        ch.info("Starting NAVIG daemon in foreground (Ctrl+C to stop)...")
        from navig.daemon.entry import main as daemon_main

        daemon_main()
    else:
        import time

        # Check the stop-intent flag.
        # • If the flag is set and this is NOT an interactive terminal (e.g. a tray app
        #   or startup script calling `navig service start` automatically), refuse to
        #   start — honouring the deliberate user stop.
        # • If the flag is set and the caller IS an interactive terminal (a human
        #   explicitly typing `navig service start`), clear both the stop flag and the
        #   watchdog deadline so the daemon is allowed to start immediately.
        from navig.daemon.service_manager import (
            clear_stop_flag,
            clear_watchdog_deadline,
            stop_flag_is_set,
        )

        if stop_flag_is_set():
            if not _stdin_is_tty():
                ch.warning(
                    "Daemon was stopped by user intent — auto-restart blocked. "
                    "To restart interactively run:  navig service start"
                )
                return
            # Interactive user override: lift the stop lock and the watchdog window.
            clear_watchdog_deadline()
            clear_stop_flag()
        else:
            clear_stop_flag()

        # Guard against the stop-watchdog race: the watchdog process spawned by
        # service_stop loops every 0.2 s calling _kill_orphan_daemons().  If we
        # spawn the new daemon while the watchdog is still mid-call (WMI query
        # can take several seconds), it will match and kill the new process.
        # The watchdog self-deletes its script file on exit, so we poll for
        # those files to disappear — up to 12 s before giving up.
        from navig.daemon.service_manager import daemon_dir  # noqa: PLC0415

        for _wdog_wait in range(60):  # 60 * 0.2 s = 12 s max
            wdog_files = list(daemon_dir().glob("navig_wdog_*.py"))
            if not wdog_files:
                break
            time.sleep(0.2)

        # Re-enable the Task Scheduler task BEFORE launching — a prior
        # `navig service stop` disables it, `schtasks /run` refuses a disabled
        # task, and the launch goes through the task by preference (see
        # `_launch_daemon`). Enabling here also arms logon/failure-restart on
        # every exit path below. Silent if the task is not installed.
        if sys.platform == "win32":
            _autostart_enable_guarded()
        ch.info("Starting NAVIG daemon in background...")
        from navig.daemon.restart_cause import record as _record_cause

        _record_cause("service start")
        _started, _how = _launch_daemon(NavigDaemon)
        if _started:
            ch.success(f"Daemon started (pid={NavigDaemon.read_pid()}, via {_how})")
            _ensure_autostart_enabled()
        else:
            ch.error("Daemon failed to start. Check logs: navig service logs")
            raise typer.Exit(1)

    if logs:
        _tail_service_logs()


# =========================================================================
# stop
# =========================================================================
@service_app.command("stop")
def service_stop(
    admin: bool = typer.Option(
        False,
        "--admin",
        "-A",
        help="Relaunch elevated (UAC on Windows, sudo on POSIX) — needed when the "
        "daemon is running as Administrator.",
    ),
):
    """
    Stop the running NAVIG daemon.

    Sends a graceful shutdown signal. Children are stopped first.
    Also sweeps any orphan daemon generations left from prior restarts
    so that all log-file handles are released.

    Examples:
        navig service stop
        navig service stop --admin   # when the daemon runs elevated
    """
    admin = admin is True  # tolerate a direct call (OptionInfo default is truthy)
    if admin and not _is_elevated():
        ch.info("Requesting elevation…")
        _report_elevated_and_exit(_relaunch_elevated(["service", "stop"]), "stopped")

    from navig.daemon.service_manager import supervising_systemd_unit

    found = supervising_systemd_unit()
    if found:
        unit, user_scope = found
        # systemd owns this daemon. No stop flag: the daemon refuses to boot while it is
        # set, so the unit's next start (at boot) would fail in a loop.
        from navig.daemon.restart_cause import record as _record_cause
        from navig.daemon.service_manager import systemd_unit_action

        _record_cause("service stop")
        ok, msg = systemd_unit_action(unit, "stop", user=user_scope)
        if not ok:
            ch.error("Couldn't stop the daemon.", msg)
            raise typer.Exit(1)
        ch.success(f"Daemon stopped ({unit})")
        disable = f"systemctl --user disable {unit}" if user_scope else f"sudo systemctl disable {unit}"
        ch.dim(f"It starts again at boot. To keep it off: {disable}")
        return

    if sys.platform == "darwin":
        from navig.daemon.service_manager import launchd_job_action, supervising_launchd_job

        job = supervising_launchd_job()
        if job:
            # launchd owns this daemon and KeepAlive respawns it, so a kill would read as
            # a failed stop. `bootout` unloads the job — the one stop launchd honors —
            # while the plist stays on disk for the next `navig service start`.
            from navig.daemon.restart_cause import record as _record_cause

            _record_cause("service stop")
            ok, msg = launchd_job_action("stop")
            if not ok:
                ch.error("Couldn't stop the daemon.", msg)
                raise typer.Exit(1)
            ch.success(f"Daemon stopped ({job})")
            ch.dim("It starts again at login. To keep it off: navig service uninstall")
            return

    import time

    from navig.daemon.service_manager import (
        set_stop_flag,
        set_watchdog_deadline,
        task_scheduler_disable,
    )
    from navig.daemon.supervisor import NavigDaemon

    # Step 0 — write stop guards BEFORE killing anything so that any external
    # watcher (tray app, Task Scheduler RestartOnFailure, HKCU\Run script) that
    # races to restart the daemon hits the entry.py guards.
    set_stop_flag()
    set_watchdog_deadline(30)

    pid = NavigDaemon.read_pid()

    # Fast path: nothing is running — report immediately without expensive
    # subprocess/WMI calls (task_scheduler_disable + _kill_orphan_daemons
    # together take 2-5 s on Windows due to PowerShell WMI querying).
    if pid is None:
        ch.info("Daemon is not running")
        return

    # Step 1 — disable Task Scheduler task so RestartOnFailure cannot fire.
    if sys.platform == "win32":
        task_scheduler_disable()

    # Step 2 — stop the supervisor gracefully (SIGTERM → wait 10 s → force-kill).
    # stop_running_daemon() handles the supervisor PID; on exit it sweeps orphan
    # workers with exclude_pid set to the supervisor so workers are caught too.
    # We do NOT call task_scheduler_end() first: schtasks /end sends TerminateProcess
    # which bypasses the supervisor's _shutdown() and leaves workers orphaned;
    # stop_running_daemon() uses taskkill which triggers the graceful exit path.
    ch.info(f"Stopping daemon (pid={pid})...")
    from navig.daemon.restart_cause import record as _record_cause

    _record_cause("service stop")
    if not NavigDaemon.stop_running_daemon():
        reason = _stop_failure_message()
        ch.error(f"Couldn't stop the daemon — {reason}")
        if not _is_elevated() and ("elevated" in reason.lower() or "denied" in reason.lower()):
            if _stdin_is_tty() and typer.confirm("Retry as Administrator?", default=True):
                _report_elevated_and_exit(_relaunch_elevated(["service", "stop"]), "stopped")
            ch.info("Retry elevated:  navig service stop --admin")
        raise typer.Exit(1)

    # Step 3 — single cleanup sweep: trap any workers that outlived shutdown or
    # any orphan generations from prior incomplete stops.  The supervisor is now
    # confirmed dead so nothing can respawn these; one pass is sufficient.
    time.sleep(0.5)  # brief settle so any graceful child exits are complete
    swept = NavigDaemon._kill_orphan_daemons()
    if swept:
        ch.info(f"Swept {len(swept)} orphan daemon process(es): {swept}")

    # Step 4 — start the 30-second orphan-kill watchdog so any external restarter
    # that ignores entry.py guards (e.g. directly spawning pythonw.exe) is still
    # swept within 0.2 s of appearing.
    _spawn_stop_watchdog()

    ch.success("Daemon stopped")


# =========================================================================
# restart
# =========================================================================
@service_app.command("restart")
def service_restart(
    admin: bool = typer.Option(
        False,
        "--admin",
        "-A",
        help="Relaunch elevated (UAC on Windows, sudo on POSIX) — needed when the "
        "daemon is running as Administrator.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Restart even though this install is a CLIENT of a remote brain",
    ),
):
    """
    Restart the NAVIG daemon.

    Examples:
        navig service restart
        navig service restart --admin   # when the daemon runs elevated
    """
    # Coerce first: this function is also called DIRECTLY (navig gateway restart →
    # service_restart()), where an unpassed typer.Option arrives as a truthy OptionInfo
    # object, not False. `is True` means "the CLI resolved --admin", never that default.
    admin = admin is True
    # Same coercion for the same reason: `navig gateway restart` calls this directly.
    force = force is True
    _enforce_start_preconditions(force)
    # If asked to elevate and we're not already, relaunch the whole command with a
    # UAC/sudo prompt and hand off — the elevated child does the real restart.
    if admin and not _is_elevated():
        ch.info("Requesting elevation…")
        _report_elevated_and_exit(_relaunch_elevated(["service", "restart"]), "restarted")

    from navig.daemon.service_manager import supervising_systemd_unit

    found = supervising_systemd_unit()
    if found:
        unit, user_scope = found
        # One atomic `systemctl restart`, performed by systemd itself — outside the
        # daemon's process tree, so it also survives being asked for from INSIDE it (the
        # gateway's restart route runs this command as a child of the daemon).
        from navig.daemon.restart_cause import record as _record_cause
        from navig.daemon.service_manager import systemd_unit_action
        from navig.daemon.supervisor import NavigDaemon

        _record_cause("service restart")
        ch.info(f"Restarting daemon via systemd ({unit})...")
        ok, msg = systemd_unit_action(unit, "restart", user=user_scope)
        if not ok:
            ch.error("Couldn't restart the daemon.", msg)
            raise typer.Exit(1)
        if _wait_for_daemon(NavigDaemon, attempts=_TASK_BOOT_WAIT_S):
            ch.success(f"Daemon restarted (pid={NavigDaemon.read_pid()}, via systemd)")
            return
        journal = f"journalctl {'--user ' if user_scope else ''}-u {unit} -n 50"
        ch.error("systemd restarted the unit but no daemon came up.", f"Check: {journal}")
        raise typer.Exit(1)

    if sys.platform == "darwin":
        from navig.daemon.service_manager import launchd_job_action, supervising_launchd_job

        job = supervising_launchd_job()
        if job:
            # `kickstart -k` is launchd's atomic restart, performed by launchd itself —
            # outside the daemon's process tree, so it also survives being asked for
            # from INSIDE it (the gateway's restart route runs this as a child).
            from navig.daemon.restart_cause import record as _record_cause
            from navig.daemon.supervisor import NavigDaemon

            _record_cause("service restart")
            ch.info(f"Restarting daemon via launchd ({job})...")
            ok, msg = launchd_job_action("restart")
            if not ok:
                ch.error("Couldn't restart the daemon.", msg)
                raise typer.Exit(1)
            if _wait_for_daemon(NavigDaemon, attempts=_TASK_BOOT_WAIT_S):
                ch.success(f"Daemon restarted (pid={NavigDaemon.read_pid()}, via launchd)")
                return
            ch.error(
                "launchd restarted the job but no daemon came up.",
                f"Check: launchctl print gui/$(id -u)/{job}",
            )
            raise typer.Exit(1)

    import time

    from navig.daemon.service_manager import (
        clear_stop_flag,
        clear_watchdog_deadline,
        task_scheduler_disable,
    )
    from navig.daemon.supervisor import NavigDaemon

    # Disable the Task Scheduler task *before* killing so RestartOnFailure
    # cannot respawn the daemon while we are mid-restart (Windows only).
    if sys.platform == "win32":
        task_scheduler_disable()  # silent if task not installed

    # Name this restart on the next boot line (chains onto a fresh api/route intent).
    from navig.daemon.restart_cause import record as _record_cause

    _record_cause("service restart")

    if NavigDaemon.is_running():
        ch.info("Stopping daemon...")
        if not NavigDaemon.stop_running_daemon():
            reason = _stop_failure_message()
            ch.error(f"Couldn't stop the daemon — {reason}")
            # If elevation is the blocker, offer a one-step elevated retry.
            if not _is_elevated() and ("elevated" in reason.lower() or "denied" in reason.lower()):
                if _stdin_is_tty() and typer.confirm("Retry as Administrator?", default=True):
                    code = _relaunch_elevated(["service", "restart"])
                    # _report_elevated_and_exit always raises, and a cancelled UAC
                    # (code None) never reached the elevated child's own re-arm —
                    # so re-arm the task we disabled above before handing off.
                    from navig.platform import capabilities

                    if capabilities.is_windows():
                        _autostart_enable_guarded()
                    _report_elevated_and_exit(code, "restarted")
                ch.info("Retry elevated:  navig service restart --admin")
            # Re-arm before bailing out: we disabled the task above, and a restart
            # that could not stop the daemon must not ALSO leave autostart off.
            if sys.platform == "win32":
                _autostart_enable_guarded()
            raise typer.Exit(1)
        time.sleep(1)
    else:
        # Sweep any orphan generations even if PID file says not running
        swept = NavigDaemon._kill_orphan_daemons()
        if swept:
            ch.info(f"Swept {len(swept)} orphan daemon process(es): {swept}")
            time.sleep(1)

    # Clear the stop-intent flag and watchdog deadline before spawning — the
    # stop flow sets these and entry.py respects them to block auto-restarts.
    # A restart is always an explicit user action, so always lift both locks.
    clear_watchdog_deadline()
    clear_stop_flag()

    # Guard against the stop-watchdog race: any watchdog spawned by service_stop
    # loops every 0.2 s calling _kill_orphan_daemons().  Poll until those files
    # are gone before spawning the new process — same logic as service_start.
    from navig.daemon.service_manager import daemon_dir  # noqa: PLC0415

    for _wdog_wait in range(60):  # 60 * 0.2 s = 12 s max
        wdog_files = list(daemon_dir().glob("navig_wdog_*.py"))
        if not wdog_files:
            break
        time.sleep(0.2)

    # Re-enable UNCONDITIONALLY, and BEFORE the launch. This used to sit inside
    # `if _started:` after the spawn, so any restart that did not observe the daemon
    # within the 10-second poll window left autostart DISABLED -- permanently, and
    # silently. The daemon frequently comes up a moment later ("Gateway ready in
    # 17.23s" is a real measurement from this machine), which produced the exact state
    # found repeatedly on the operator's install: daemon RUNNING, scheduled task
    # DISABLED, so nothing would restart it after a reboot or a crash.
    #
    # `restart` means "end up running", so the task must be armed on EVERY exit path —
    # and it must be armed before `_launch_daemon`, which starts the daemon THROUGH the
    # task by preference (`schtasks /run` refuses a disabled task). A deliberate
    # `navig service stop` is a different command and still leaves it off.
    if sys.platform == "win32":
        _autostart_enable_guarded()  # respects autostart_optout

    ch.info("Starting daemon...")
    _started, _how = _launch_daemon(NavigDaemon)

    if _started:
        ch.success(f"Daemon restarted (pid={NavigDaemon.read_pid()}, via {_how})")
        _ensure_autostart_enabled()
    else:
        ch.error("Daemon failed to start. Check: navig service logs")
        raise typer.Exit(1)


# =========================================================================
# reachability helper — shared by `service status` + onboarding; NOT a command
# =========================================================================
def deck_ui_installed() -> bool:
    """True when this machine has a Deck UI bundle the gateway can serve.

    A cheap stand-in for ``gateway/deck/routes/static_assets._find_deck_static_dir`` —
    importing that pulls the whole deck package. Measured on a fresh PyPI install: no
    bundle (``navig-deck`` is not published), the gateway logged "API only, no SPA", yet
    setup and `navig service status` said "(the Deck API + UI)" and `navig deck open`
    promised the gateway "already serves it".
    """
    import importlib.util
    from pathlib import Path

    try:
        if importlib.util.find_spec("navig_deck") is not None:
            return True
    except (ImportError, ValueError):
        pass
    try:
        from navig.config import get_config_manager

        gc = get_config_manager().global_config or {}
        override = str(((gc.get("deck") or {}) if isinstance(gc, dict) else {}).get("static_dir") or "")
        if override and (Path(override).expanduser() / "index.html").is_file():
            return True
    except Exception:  # noqa: BLE001
        pass
    import navig

    repo = Path(navig.__file__).resolve().parent.parent.parent  # a monorepo checkout
    return any(
        (d / "index.html").is_file()
        for d in (repo / "core" / "deck-static", repo / "apps" / "deck" / "out", repo / "apps" / "deck" / "dist")
    )


def gateway_label() -> str:
    """What the gateway URL serves here — said once, for setup and `service status`."""
    return "the Deck API + UI" if deck_ui_installed() else "the Deck API; no Deck UI installed"


def reachability_summary() -> dict[str, str]:
    """How this brain is reached + where to open the deck — a single source of
    truth shared by ``navig service status`` and the onboarding final dashboard.

    Pure config read (no daemon import), so it's safe to call from onboarding.
    Mirrors ``cloud/manager.py`` mode resolution: lighthouse > direct > tunnel,
    falling back to local-only when ``cloud.enabled`` is false.

    Returns ``mode``, ``reach_url`` (the public edge, or the local gateway when
    local-only), ``gateway_url`` (always the loopback Deck API/UI), and
    ``deck_url`` (where to open the deck — the deployed deck if set, else the
    reachable edge, else the local gateway).
    """
    try:
        # Live-first: follow the self-healed port from ~/.navig/gateway.json when
        # the daemon is up; falls back to config instantly when it isn't (still
        # safe to call from onboarding — no daemon import, just a loopback probe).
        from navig.gateway_client import gateway_live_defaults

        port = gateway_live_defaults()[0]
    except Exception:  # noqa: BLE001
        port = 8789
    lighthouse = public = deck_public = ""
    enabled = True
    try:
        from navig.config import get_config_manager

        gc = get_config_manager().global_config or {}
        cloud = gc.get("cloud", {}) if isinstance(gc, dict) else {}
        deck = gc.get("deck", {}) if isinstance(gc, dict) else {}
        lighthouse = str(cloud.get("lighthouse_url") or "").strip().rstrip("/")
        public = str(cloud.get("public_url") or "").strip().rstrip("/")
        enabled = bool(cloud.get("enabled", True))
        deck_public = str((deck or {}).get("public_url") or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001
        pass
    if enabled and not lighthouse and not public:
        # A tunnel exists only where NavigGateway.start() runs _start_cloud_manager: the
        # daemon's `gateway` child (daemon/config.json, default OFF — the default
        # telegram-bot worker serves the deck but opens no tunnel), and only when the
        # relay gate allows it. Measured on a fresh install: the final setup screen said
        # "Reachability: tunnel" right after the operator chose "Local-only", while
        # nothing but SSH listened beyond loopback.
        try:
            from navig.daemon.entry import _as_bool
            from navig.daemon.entry import _load_config as _daemon_config

            enabled = _as_bool(_daemon_config().get("gateway", False), False)
        except Exception:  # noqa: BLE001
            pass
        if enabled:
            try:
                from navig.license import current_status
                from navig.license.relay_gate import evaluate_relay_access

                enabled = evaluate_relay_access(current_status()).allowed
            except Exception:  # noqa: BLE001 — the gateway degrades open too
                pass
    mode = (
        "lighthouse"
        if lighthouse
        else "direct"
        if public
        else ("tunnel" if enabled else "local-only")
    )
    gateway_url = f"http://127.0.0.1:{port}"
    reach_url = lighthouse or public or gateway_url
    # The deck opens at: a separately-deployed deck (Cloudflare Pages) if set,
    # else the reachable edge (the gateway serves the prebuilt SPA), else local.
    deck_url = deck_public or reach_url
    return {
        "mode": mode,
        "reach_url": reach_url,
        "gateway_url": gateway_url,
        "deck_url": deck_url,
        "gateway_port": str(port),
    }


# =========================================================================
# status
# =========================================================================
@service_app.command("status")
def service_status(
    json_output: bool = typer.Option(False, "--json", help="JSON output"),
):
    """
    Show NAVIG daemon status.

    Examples:
        navig service status
        navig service status --json
    """
    import json

    from navig.daemon import service_manager as sm
    from navig.daemon.supervisor import NavigDaemon

    if json_output:
        running, detail = sm.status()
        state = NavigDaemon.read_state()
        pid = NavigDaemon.read_pid()
        # state.json's `alive` is a boot/restart snapshot: a child in its restart
        # back-off still carries `alive: true` with a dead pid. Report the pid
        # verified NOW (null when it cannot be checked), keep the snapshot beside it.
        children = []
        for child in (state.get("children", []) if state else []):
            if isinstance(child, dict):
                child = {
                    **child,
                    "alive_snapshot": child.get("alive"),
                    "alive": sm._child_is_live(child.get("pid")),
                }
            children.append(child)
        out = {
            "running": running,
            "pid": pid,
            "children": children,
            "detail": detail,
            "elevated": _process_is_elevated(pid),  # True/False/None (undeterminable)
        }
        print(json.dumps(out, indent=2))
        return

    running, detail = sm.status()
    ch.console.print()
    if running:
        ch.success("NAVIG Daemon is RUNNING")
    else:
        ch.info("NAVIG Daemon is STOPPED")
    ch.console.print()
    for line in detail.split("\n"):
        ch.console.print(f"  {line}")

    # Proactive: a daemon running elevated can't be stopped/restarted from a normal
    # terminal — surface the one-step remedy here instead of at a failed restart.
    if running and _process_is_elevated(NavigDaemon.read_pid()) and not _is_elevated():
        ch.console.print()
        ch.console.print(
            "  [yellow]⚠ Running elevated (Administrator)[/yellow] — stop/restart from "
            "this terminal needs [bold]--admin[/bold]"
        )
        ch.console.print("    e.g.  navig service restart --admin")

    # Reachability + how to open the deck (P4) — answer "what's running / what next".
    s = reachability_summary()
    ch.console.print()
    ch.console.print(f"  Gateway:      {s['gateway_url']}  ({gateway_label()})")
    ch.console.print(f"  Reachability: {s['mode']}  ({s['reach_url']})")
    ch.console.print(f"  Deck URL:     {s['deck_url']}")
    ch.console.print(f"  Open the deck: [bold]navig deck open[/bold]   (or browse the URL above)")
    if not running:
        ch.console.print("  Start it:      [bold]navig service start[/bold]")
    ch.console.print(f"  Change reach:  navig cloud direct <url> | navig lighthouse deploy")
    ch.console.print()


# =========================================================================
# pids — the contract for external process sweepers
# =========================================================================
@service_app.command("pids")
def service_pids(
    json_output: bool = typer.Option(False, "--json", help="Structured output for tools"),
    plain: bool = typer.Option(
        False, "--plain", help="One pid per line — for a sweeper's exclusion list"
    ),
):
    """
    The pids an external process sweeper must spare — every navig-owned tree.

    To a cleanup script a navig daemon and a leaked helper look the same: python,
    parent gone. On this operator's machine an hourly sweep killed the daemon twice
    before this existed. Roots are the pid files navig writes (supervisor, gateway,
    agent, standalone worker), verified as still owned (a recycled pid is not listed), then expanded
    to descendants. A sweeper that must not depend on navig being runnable can read
    the same files directly — see `navig service pids --json` for their paths.

    Examples:
        navig service pids
        navig service pids --plain        # feed to an exclusion list
        navig service pids --json
    """
    import json

    from navig.daemon.supervisor import NavigDaemon

    trees = NavigDaemon.owned_process_trees()
    if json_output:
        print(json.dumps({"trees": trees}, indent=2))
        return
    if plain:
        for t in trees:
            for m in t["members"]:
                print(m["pid"])
        return
    if not trees:
        ch.info("No navig-owned process trees are running (nothing to spare)")
        return

    from navig.console_helper import Table

    tbl = Table(box=None, show_header=True, padding=(0, 2))
    tbl.add_column("Role", no_wrap=True)
    tbl.add_column("PID", no_wrap=True, justify="right")
    tbl.add_column("Process", no_wrap=True)
    tbl.add_column("Pid file", overflow="fold")  # a path has no spaces to wrap at
    for t in trees:
        for i, m in enumerate(t["members"]):
            tbl.add_row(
                t["role"] if i == 0 else "  └",
                str(m["pid"]),
                m.get("name") or "?",
                t["pid_file"] if i == 0 else "",
            )
    ch.console.print(tbl)
    total = sum(len(t["members"]) for t in trees)
    ch.dim(
        f"{total} pid(s) across {len(trees)} tree(s) · a sweeper spares all of them: navig service pids --plain"
    )


# =========================================================================
# uninstall
# =========================================================================
@service_app.command("uninstall")
def service_uninstall(
    method: str | None = typer.Option(None, "--method", "-m", help="nssm, task, or systemd"),
    admin: bool = typer.Option(
        False,
        "--admin",
        "-A",
        help="Relaunch elevated (UAC on Windows, sudo on POSIX) — needed when the "
        "daemon runs as Administrator or the service was installed with admin rights.",
    ),
):
    """
    Remove NAVIG daemon service.

    Examples:
        navig service uninstall
        navig service uninstall --method systemd
        navig service uninstall --method task
        navig service uninstall --admin        # when the daemon runs elevated
    """
    admin = admin is True  # tolerate a direct call (OptionInfo default is truthy)
    # Forward --method through the elevated relaunch so the child removes the same
    # backend the operator asked for.
    elevate_args = ["service", "uninstall"] + (["--method", method] if method else [])
    if admin and not _is_elevated():
        ch.info("Requesting elevation…")
        _report_elevated_and_exit(_relaunch_elevated(elevate_args), "uninstalled")

    from navig.daemon import service_manager as sm
    from navig.daemon.supervisor import NavigDaemon

    # Stop first
    if NavigDaemon.is_running():
        ch.info("Stopping daemon...")
        if not NavigDaemon.stop_running_daemon():
            reason = _stop_failure_message()
            ch.error(f"Failed to stop running daemon before uninstall — {reason}")
            if not _is_elevated() and ("elevated" in reason.lower() or "denied" in reason.lower()):
                if _stdin_is_tty() and typer.confirm("Retry as Administrator?", default=True):
                    _report_elevated_and_exit(_relaunch_elevated(elevate_args), "uninstalled")
                ch.info("Retry elevated:  navig service uninstall --admin")
            raise typer.Exit(1)

    ok, msg = sm.uninstall(method=method)
    if ok:
        ch.success(msg)
    else:
        ch.error(msg)
        raise typer.Exit(1)


# =========================================================================
# logs
# =========================================================================
@service_app.command("logs")
def service_logs(
    follow: bool = typer.Option(False, "--follow", "-f", help="Follow log output"),
    lines: int = typer.Option(50, "--lines", "-n", min=1, help="Number of lines to show"),
    child: str | None = typer.Option(
        None, "--child", "-c", help="Show specific child log (e.g. 'children')"
    ),
):
    """
    Show NAVIG daemon logs.

    Examples:
        navig service logs
        navig service logs -f
        navig service logs -n 100
        navig service logs --child children
    """
    log_dir = _log_dir()

    if child:
        log_file = log_dir / f"{child}.log"
    else:
        log_file = log_dir / "daemon.log"

    if not log_file.exists():
        ch.info(f"No log file found: {log_file}")
        ch.info("Start the daemon first: navig service start")
        return

    if follow:
        ch.info(f"Following {log_file.name} (Ctrl+C to stop)...")
        import time

        with open(log_file, encoding="utf-8", errors="replace") as f:
            # Go to end
            f.seek(0, 2)
            try:
                while True:
                    line = f.readline()
                    if line:
                        print(line.rstrip())
                    else:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                pass  # user interrupted; clean exit
    else:
        # Read last N lines
        try:
            all_lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in all_lines[-lines:]:
                print(line)
        except Exception as e:
            ch.error(f"Error reading log: {e}")
            raise typer.Exit(1)


# =========================================================================
# config
# =========================================================================
@service_app.command("config")
def service_config(
    show: bool = typer.Option(True, "--show/--edit", help="Show or edit config"),
):
    """
    Show or manage daemon configuration.

    Config file: ~/.navig/daemon/config.json

    Examples:
        navig service config
        navig service config --edit
    """
    import json

    from navig.daemon.entry import save_default_config

    config_path = save_default_config()

    if show:
        try:
            cfg = json.loads(config_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            ch.error(f"Failed to read daemon config: {exc}")
            raise typer.Exit(1) from exc
        ch.info("Daemon Configuration")
        ch.console.print(f"  File: {config_path}")
        ch.console.print()
        for k, v in cfg.items():
            ch.console.print(f"  {k}: {v}")
    else:
        # Open in editor
        import subprocess

        editor = "code" if sys.platform == "win32" else (os.environ.get("EDITOR", "nano"))
        try:
            from navig.platform.opener import editor_argv  # noqa: PLC0415

            subprocess.run([*editor_argv(editor), str(config_path)])
        except Exception:
            ch.info(f"Edit manually: {config_path}")
