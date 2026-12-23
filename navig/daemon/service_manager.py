"""
NAVIG Service Manager — cross-platform service installation.

Supports multiple backends:
  1. systemd (Linux — recommended)
  2. NSSM    (Windows, recommended if admin + nssm available)
  3. Task Scheduler (Windows, no admin needed for "on login" tasks)
  4. Manual instructions as fallback

All methods ultimately wrap the same command:
    python -m navig.daemon.entry

So the supervisor daemon starts and manages subsystems internally.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import ctypes
except ImportError:
    ctypes = None

from navig.core.proc_text import console_encoding
from navig.core.yaml_io import atomic_write_text
from navig.platform import paths

SERVICE_NAME = "NavigDaemon"
TASK_NAME = "NAVIG Daemon"
#: An on-demand sibling task that runs `navig service restart` OUTSIDE the daemon's
#: process tree. Anything inside the tree (the gateway's /api/daemon/restart, a bot
#: command) cannot restart the daemon itself: `stop_running_daemon` kills the
#: supervisor with `taskkill /T`, and the restarter is a descendant. Measured: it
#: died mid-stop, after disabling autostart and before re-enabling it.
TASK_RESTART_NAME = "NAVIG Daemon Restart"
SYSTEMD_UNIT = "navig-agent"  # Linux systemd unit name
LAUNCHD_LABEL = "run.navig.daemon"  # macOS LaunchAgent label (and plist file name)


# Paths are resolved at CALL time (config_dir() honours NAVIG_CONFIG_DIR) —
# frozen module constants would point service install/stop state at the real
# user home before test/daemon isolation applies
# (see navig/vault/migrate.py:_legacy_db_path).
def _navig_home() -> Path:
    return paths.config_dir()


def _log_dir() -> Path:
    """The one log directory — ``paths.log_dir()``, not ``<config>/logs``.

    The service manager opened the daemon's stdout/stderr here while the supervisor wrote
    ``log_dir()/daemon.log``; two daemon logs existed side by side (measured: 969,294 B
    canonical vs 241 B legacy on a live install).
    """
    return paths.log_dir()


def daemon_dir() -> Path:
    """Public call-time resolver for the daemon state directory."""
    return _navig_home() / "daemon"


def _python_exe() -> str:
    return sys.executable


def _pythonw_exe() -> str:
    """Return pythonw.exe path (windowless) if available, else python.exe."""
    if sys.platform == "win32":
        pw = Path(sys.executable).parent / "pythonw.exe"
        if pw.exists():
            return str(pw)
    return sys.executable


def _daemon_command(*, windowless: bool = True) -> list[str]:
    """The command that launches the supervised daemon."""
    exe = _pythonw_exe() if windowless else _python_exe()
    return [exe, "-m", "navig.daemon.entry"]


def _ensure_dirs() -> None:
    _log_dir().mkdir(parents=True, exist_ok=True)
    daemon_dir().mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Stop-intent flag
# ---------------------------------------------------------------------------

# Written by service_stop() before sweeping orphans.  Checked by
# daemon/entry.py on startup: if the flag exists the daemon refuses to start
# so that external "watchers" (tray apps, startup scripts) that call
# `navig service start` or spawn the daemon directly are blocked until a
# deliberate `navig service start` clears it.

def _stop_flag_path() -> Path:
    return daemon_dir() / "stop_requested"


def _watchdog_deadline_path() -> Path:
    return daemon_dir() / "stop_watchdog_deadline"


def set_stop_flag() -> None:
    """Create the stop-intent flag so the daemon refuses to auto-restart."""
    try:
        flag = _stop_flag_path()
        flag.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(flag, "1")
    except Exception:  # noqa: BLE001
        pass  # best-effort; never block the stop path


def clear_stop_flag() -> None:
    """Remove the stop-intent flag so the daemon is allowed to start."""
    try:
        _stop_flag_path().unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def stop_flag_is_set() -> bool:
    """Return True if a deliberate stop has been requested."""
    return _stop_flag_path().exists()


# ---------------------------------------------------------------------------
# Watchdog deadline helpers
# ---------------------------------------------------------------------------

def set_watchdog_deadline(seconds: int = 30) -> None:
    """Write a UNIX-timestamp deadline for the orphan-kill watchdog.

    The watchdog reads this file and loops until ``time.time()`` exceeds the
    deadline OR the file is deleted.  Using a separate file (not the stop-intent
    flag) means the watchdog is immune to external callers that clear the stop
    flag via ``clear_stop_flag()``.
    """
    import time as _time

    try:
        deadline = _watchdog_deadline_path()
        deadline.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(deadline, str(_time.time() + seconds))
    except Exception:  # noqa: BLE001
        pass


def clear_watchdog_deadline() -> None:
    """Delete the watchdog deadline file, causing the watchdog to exit on its next tick."""
    try:
        _watchdog_deadline_path().unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


def watchdog_deadline_active() -> bool:
    """Return True if the stop-watchdog deadline is still in the future.

    Used by ``daemon/entry.py`` to refuse auto-restarts during the watchdog window.
    """
    import time as _time

    try:
        val = float(_watchdog_deadline_path().read_text(encoding="utf-8").strip())
        return _time.time() < val
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Detection helpers
# ---------------------------------------------------------------------------


def has_nssm() -> bool:
    return shutil.which("nssm") is not None


def is_admin() -> bool:
    """Check if running with administrator privileges (Windows)."""
    if sys.platform != "win32":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        if ctypes is None:
            return False
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


# ---------------------------------------------------------------------------
# NSSM backend
# ---------------------------------------------------------------------------


def _register_nssm_restart_task() -> tuple[bool, str]:
    """Register the on-demand restart task for the NSSM backend.

    The daemon cannot restart itself from inside its own process tree, so the
    gateway's restart route runs this task. Its action is ``nssm restart``, which
    needs the elevation the installer already had (``HighestAvailable``).
    """
    refusal = _refuse_task_mutation("nssm-restart-task")
    if refusal is not None:
        return refusal
    nssm_exe = shutil.which("nssm") or "nssm"
    try:
        restart_xml = daemon_dir() / "navig-restart-task.xml"
        restart_xml.parent.mkdir(parents=True, exist_ok=True)
        restart_xml.write_text(
            _schtasks_restart_xml(nssm_exe, f'restart "{SERVICE_NAME}"', "HighestAvailable"),
            encoding="utf-16",
        )
        r = subprocess.run(
            ["schtasks", "/create", "/tn", TASK_RESTART_NAME, "/xml", str(restart_xml), "/f"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
    return True, f"Task '{TASK_RESTART_NAME}' registered"


def nssm_install(start_now: bool = True) -> tuple[bool, str]:
    """Install the daemon as a Windows service via NSSM."""
    _ensure_dirs()
    cmd = _daemon_command(windowless=True)
    python = cmd[0]
    args = " ".join(cmd[1:])

    try:
        # Install
        subprocess.run(
            ["nssm", "install", SERVICE_NAME, python, args],
            check=True,
            capture_output=True,
        )
        # Set working directory
        subprocess.run(
            ["nssm", "set", SERVICE_NAME, "AppDirectory", str(_navig_home())],
            capture_output=True,
        )
        # Description
        subprocess.run(
            [
                "nssm",
                "set",
                SERVICE_NAME,
                "Description",
                "NAVIG persistent daemon (bot + gateway)",
            ],
            capture_output=True,
        )
        # Auto-start
        subprocess.run(
            ["nssm", "set", SERVICE_NAME, "Start", "SERVICE_AUTO_START"],
            capture_output=True,
        )
        # Stdout / Stderr logs
        subprocess.run(
            [
                "nssm",
                "set",
                SERVICE_NAME,
                "AppStdout",
                str(_log_dir() / "service.stdout.log"),
            ],
            capture_output=True,
        )
        subprocess.run(
            [
                "nssm",
                "set",
                SERVICE_NAME,
                "AppStderr",
                str(_log_dir() / "service.stderr.log"),
            ],
            capture_output=True,
        )
        # Restart on crash
        subprocess.run(
            ["nssm", "set", SERVICE_NAME, "AppExit", "Default", "Restart"],
            capture_output=True,
        )
        # Environment: pass current env + NAVIG markers.
        # NAVIG_CONFIG_DIR is the CANONICAL var config_dir() (and vault, gateway.json, the
        # single-instance/supersede scoping — everything downstream) reads; NAVIG_HOME is a
        # legacy alias only memory/paths + theme honour. Writing NAVIG_HOME alone split the
        # daemon: with a custom install home, config_dir() fell back to the default ~/.navig
        # while memory followed NAVIG_HOME. Both are written to the SAME value, so every
        # reader resolves the same home and no divergence is possible.
        _home = _navig_home()
        env_str = f"NAVIG_SERVICE=1\nNAVIG_CONFIG_DIR={_home}\nNAVIG_HOME={_home}"
        subprocess.run(
            ["nssm", "set", SERVICE_NAME, "AppEnvironmentExtra", env_str],
            capture_output=True,
        )

        ok_task, task_msg = _register_nssm_restart_task()
        note = "" if ok_task else f" (restart task not registered: {task_msg})"

        if start_now:
            subprocess.run(["nssm", "start", SERVICE_NAME], check=True, capture_output=True)
            return True, f"Service '{SERVICE_NAME}' installed and started via NSSM{note}"
        return True, f"Service '{SERVICE_NAME}' installed via NSSM (not started){note}"

    except subprocess.CalledProcessError as e:
        err = e.stderr.decode("utf-8", errors="replace") if e.stderr else str(e)
        # An install that predates the restart task: `nssm install` refuses because
        # the service exists, but re-running `service install` is the advertised
        # remedy, so still register the task.
        note = ""
        try:
            exists = subprocess.run(
                ["nssm", "status", SERVICE_NAME], capture_output=True
            ).returncode == 0
        except (OSError, subprocess.SubprocessError):
            exists = False
        if exists and _register_nssm_restart_task()[0]:
            note = f" (the service already exists; task '{TASK_RESTART_NAME}' registered)"
        return False, f"NSSM install failed: {err}{note}"


def nssm_uninstall() -> tuple[bool, str]:
    try:
        subprocess.run(["nssm", "stop", SERVICE_NAME], capture_output=True)
        subprocess.run(["nssm", "remove", SERVICE_NAME, "confirm"], check=True, capture_output=True)
        _remove_orphaned_restart_task()
        return True, "Service removed via NSSM"
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode("utf-8", errors="replace") if e.stderr else str(e)
        return False, f"NSSM uninstall failed: {err}"


def _remove_orphaned_restart_task() -> None:
    """Delete the restart task unless the Task Scheduler daemon task still needs it."""
    if _refuse_task_mutation("remove-restart-task") is not None:
        return
    try:
        daemon_task = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME], capture_output=True, timeout=15
        )
        if daemon_task.returncode != 0:
            subprocess.run(
                ["schtasks", "/delete", "/tn", TASK_RESTART_NAME, "/f"],
                capture_output=True,
                timeout=15,
            )
    except (OSError, subprocess.TimeoutExpired):
        pass  # best-effort: a leftover on-demand task has no trigger


def nssm_status() -> tuple[bool, str]:
    try:
        result = subprocess.run(["nssm", "status", SERVICE_NAME], capture_output=True, text=True)
        running = "SERVICE_RUNNING" in result.stdout
        return running, result.stdout.strip()
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# Task Scheduler backend (no admin required for "on login")
# ---------------------------------------------------------------------------


def _py_str_literal(value: str) -> str:
    """``value`` as a single-quoted Python literal safe inside the task's ``-c "..."``.

    ``repr()`` switches to double quotes for a string holding a ``'`` — which would end
    the outer ``-c "..."`` argument — so escape by hand. A valid Windows path never holds
    a ``"``; a home such as ``C:/Users/<user'name>/.navig`` used to yield a SyntaxError
    and a task that exited before the daemon started.
    """
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _task_env_setup(home: Path) -> str:
    """The env assignments the scheduled task bakes in, as executable Python.

    Split out so a test can execute exactly these — and only these — without also
    running the log redirection, which would hijack the test session's stdout.
    """
    h = _py_str_literal(str(home).replace("\\", "/"))
    return (
        "os.environ['NAVIG_SERVICE']='1'; "
        f"os.environ['NAVIG_CONFIG_DIR']={h}; "
        f"os.environ['NAVIG_HOME']={h}; "
    )


def _task_log_redirect(home: Path, log_name: str) -> str:
    """Point stdout/stderr at ``<home>/daemon/<log_name>``, best-effort, as one line.

    A ``-c`` one-liner cannot hold a ``try`` statement, so the guarded block goes
    through ``exec`` with escaped newlines. A boot log that cannot be opened (an ACL,
    a directory in its place) must fall back to the windowless start, not abort it.
    """
    d = _py_str_literal(str(home).replace("\\", "/") + "/daemon")
    log = _py_str_literal(log_name)
    return (
        f"_d={d}; _log=os.path.join(_d, {log}); "
        "exec('try:\\n os.makedirs(_d, exist_ok=True)\\n"
        " _f=open(_log, \\'a\\', encoding=\\'utf-8\\', buffering=1)\\n"
        " sys.stdout=sys.stderr=_f\\nexcept OSError:\\n pass'); "
    )


def _task_bootstrap_args(home: Path) -> str:
    """The `-c` bootstrap the scheduled task runs.

    A Task Scheduler `<Exec>` action has NO environment mechanism (unlike systemd's
    `Environment=` or NSSM's AppEnvironmentExtra) — the task inherits only the user's
    PERSISTENT env, not whatever `NAVIG_CONFIG_DIR` the install shell had. So a daemon
    installed with a custom home ran its config/vault/gateway/supersede against the default
    ~/.navig while only memory followed the custom home (the #302 split brain, through the
    Windows fallback door).

    Rather than a wrapper .cmd (console flash) or `setx` (pollutes the user's global env),
    the task launches `pythonw -c <bootstrap>`, which sets the vars in os.environ BEFORE any
    navig import, then hands off to the daemon module exactly as `-m navig.daemon.entry`
    would. Forward-slash the home (Windows accepts it) to avoid a trailing-backslash killing
    the string literal. NAVIG_HOME is assigned too, not setdefault: memory/paths prefers it,
    so a persistent ambient NAVIG_HOME would otherwise reopen the split brain (NSSM and
    systemd assign both unconditionally for the same reason).

    **stdout/stderr are pointed at daemon/boot.log first.** `pythonw` has no console: its
    streams are None, so a boot that fails leaves the task with `Last Result: 1` and not one
    byte of evidence anywhere — which is exactly how an installed autostart delivered nothing
    for a day without anyone being able to say why. A file the boot can talk to costs one
    open() and turns the next silent failure into a readable line. Opened line-buffered and
    append-only; a failure to open it must never stop the daemon from starting.
    """
    return (
        f'-c "import os, sys; '
        f"{_task_env_setup(home)}"
        f"{_task_log_redirect(home, 'boot.log')}"
        f"import runpy; runpy.run_module('navig.daemon.entry', run_name='__main__', alter_sys=True)\""
    )


def _task_restart_args(home: Path) -> str:
    """The `-c` bootstrap the RESTART task runs: `navig service restart`, with the
    same env baking as the daemon task and stdout to daemon/restart.log (pythonw
    has no console; a restart that fails must leave a readable line)."""
    return (
        f'-c "import os, sys; '
        f"{_task_env_setup(home)}"
        f"{_task_log_redirect(home, 'restart.log')}"
        f"sys.argv=['navig', 'service', 'restart']; "
        f"import runpy; runpy.run_module('navig', run_name='__main__', alter_sys=True)\""
    )


def _task_user_id() -> str:
    r"""``DOMAIN\user`` of the account registering the task, XML-escaped.

    Both task XMLs name it. A ``LogonTrigger`` with no ``UserId`` means "when ANY user
    logs on", which only an administrator may register — measured on a clean Windows 11
    VM: a standard user's ``navig service install --method task`` failed with "Access is
    denied", and the same XML with this UserId registered fine ("Interactive only").
    """
    from xml.sax.saxutils import escape as _xml_escape

    user = os.environ.get("USERNAME") or ""
    if not user:
        import getpass

        user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN") or os.environ.get("COMPUTERNAME") or ""
    return _xml_escape(f"{domain}\\{user}" if domain else user)


def _schtasks_restart_xml(
    command: str | None = None, arguments: str | None = None, run_level: str = "LeastPrivilege"
) -> str:
    """The on-demand restart task: NO triggers — it runs only when asked (see
    ``task_scheduler_run_restart``), by the gateway's restart route or anything
    else living inside the daemon's tree. Its parent is the Task Scheduler
    service, so the tree kill it performs cannot reach it. Pure text: builds XML,
    mutates nothing."""
    from xml.sax.saxutils import escape as _xml_escape

    home = _navig_home()
    python = _xml_escape(command or _pythonw_exe())
    workdir = _xml_escape(str(home))
    args = _xml_escape(arguments if arguments is not None else _task_restart_args(home))
    user_id = _task_user_id()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>NAVIG daemon restart — on demand, from outside the daemon's process tree</Description>
  </RegistrationInfo>
  <Triggers />
  <Principals>
    <Principal>
      <UserId>{user_id}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>{run_level}</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions>
    <Exec>
      <Command>{python}</Command>
      <Arguments>{args}</Arguments>
      <WorkingDirectory>{workdir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>"""


def _schtasks_xml(start_now: bool = True) -> str:
    """Generate a Task Scheduler XML definition.

    ``start_now=False`` (``service install --no-start``) promises "will start on next
    login", but the repeating TimeTrigger below starts at 2020-01-01 — it would launch
    the daemon within five minutes of the install. A deferred install therefore carries
    the watchdog on the LOGON trigger instead (same PT5M repetition, armed only once
    the next login fires it) and registers no TimeTrigger.
    """
    from xml.sax.saxutils import escape as _xml_escape

    logon_repetition = (
        ""
        if start_now
        else """
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>"""
    )
    time_trigger = (
        """
    <TimeTrigger>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>2020-01-01T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>"""
        if start_now
        else ""
    )

    home = _navig_home()
    python = _xml_escape(_pythonw_exe())
    workdir = _xml_escape(str(home))
    # The task has no env mechanism, so bake NAVIG_CONFIG_DIR into the launch (see
    # _task_bootstrap_args). XML-escape everything interpolated — a username with '&' would
    # otherwise produce malformed XML (the WorkingDirectory + Command were previously raw).
    args = _xml_escape(_task_bootstrap_args(home))
    user_id = _task_user_id()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>NAVIG persistent daemon — Telegram bot, gateway</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <UserId>{user_id}</UserId>
      <Enabled>true</Enabled>{logon_repetition}
    </LogonTrigger>
    <!-- A repeating trigger, deliberately, and ONLY because the bootstrap is now
         idempotent. Read this before changing either half.

         The daemon detaches, so the process Task Scheduler launches exits at once
         and the instance is marked COMPLETE. RestartOnFailure therefore never
         applies, and a LogonTrigger does not fire again while the user stays
         logged in. Net effect: a dead daemon stayed dead, and an operator lost
         days of daily check-ins with every status light green.

         This trigger was withheld once, on measurement: with supervisor 8732
         healthy and serving, two further firings produced supervisors 8968 and
         75516, and daemon/state.json showed the NEWCOMER had taken over the pid
         file. Three supervisors and two gateways, growing every interval. A task
         that cannot recover beat one that multiplies daemons.

         What changed: navig.daemon.entry now asks NavigDaemon.is_running() and
         RETURNS (exit 0, so the launcher records success) when a daemon is
         already up. Verified on a live install by running this very task with
         the daemon serving: LastTaskResult 0, and the process table still held
         exactly the original supervisor and gateway.

         PT5M is measured, not guessed: a no-op duplicate launch costs about 0.6s,
         so 288 firings a day is roughly 3 minutes of CPU, bounding recovery
         latency at 5 minutes. The check-ins this protects run at fixed times.

         If you ever remove the idempotency guard in navig/daemon/entry.py, remove
         this trigger in the SAME change. tests/daemon/test_autostart_watchdog.py
         pins them together so that cannot be done by accident. -->{time_trigger}
  </Triggers>
  <Principals>
    <Principal>
      <UserId>{user_id}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <!-- Normal priority. Omitted, Task Scheduler uses 7 = BELOW_NORMAL CPU + LOW
         I/O, inherited by every daemon child: on a busy machine a 0.3 s deck read
         took 18-42 s. 4-6 is the "normal" band. -->
    <Priority>5</Priority>
  </Settings>
  <Actions>
    <Exec>
      <Command>{python}</Command>
      <Arguments>{args}</Arguments>
      <WorkingDirectory>{workdir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>"""


def _refuse_task_mutation(operation: str) -> tuple[bool, str] | None:
    """Block a test process from mutating the OPERATOR'S real scheduled task.

    ``TASK_NAME`` is the bare literal ``"NAVIG Daemon"`` -- there is no config-dir
    scoping on Task Scheduler the way there now is on the daemon's pid file and log
    dir, and there cannot be: the task is a machine-level object, not a file under a
    config root. So any code path that reaches ``schtasks /change ... /disable`` from
    a test disables the autostart of whoever is running the suite, silently, and it
    stays off until someone notices their daemon never came back from a reboot.

    That is the #1189 class (a test writing the operator's live daemon state) applied
    to the one remaining unscoped OS-level mutation. **Measured before adding this:
    the full `tests/service` suite (110 tests) leaves the task Ready, so this is a
    floor placed BEFORE something falls through it, not a bug report** -- but nine
    tests invoke `service stop` / `restart` / `uninstall` without stubbing these
    helpers, and they are one refactor away from arriving here.

    Reads (`task_scheduler_status`, `_health`, `_enabled_state`) are deliberately NOT
    guarded: observing the machine harms nothing, and several tests legitimately drive
    them with a stubbed ``subprocess``.

    Returns the ``(ok, detail)`` tuple every caller already returns, or ``None`` when
    the operation may proceed. Set ``NAVIG_ALLOW_TASK_MUTATION=1`` to opt in -- for a
    test that genuinely means to exercise Task Scheduler on a throwaway machine.
    """
    # `PYTEST_CURRENT_TEST` covers the CLI a test drives through `subprocess`: the child
    # has a fresh `sys.modules` without pytest but inherits the environment.
    if "pytest" not in sys.modules and not os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    if os.environ.get("NAVIG_ALLOW_TASK_MUTATION") == "1":
        return None
    return False, (
        f"refusing to {operation} the '{TASK_NAME}' scheduled task from a test "
        "process: it is a machine-level object and cannot be isolated by config dir, "
        "so this would change the autostart of whoever is running the suite. Stub the "
        "helper, or set NAVIG_ALLOW_TASK_MUTATION=1 if you really mean it."
    )


def task_scheduler_install(start_now: bool = True) -> tuple[bool, str]:
    """Install via Windows Task Scheduler (no admin needed)."""
    refusal = _refuse_task_mutation("install")
    if refusal is not None:
        return refusal
    _ensure_dirs()
    xml_path = daemon_dir() / "navig-task.xml"
    xml_path.write_text(_schtasks_xml(start_now=start_now), encoding="utf-16")

    try:
        subprocess.run(
            ["schtasks", "/create", "/tn", TASK_NAME, "/xml", str(xml_path), "/f"],
            check=True,
            capture_output=True,
        )
        # The on-demand restart task rides along. Best-effort: the daemon task is
        # the install; a restart task that could not be registered costs the
        # deck's Restart button, which then says so.
        try:
            restart_xml = daemon_dir() / "navig-restart-task.xml"
            restart_xml.write_text(_schtasks_restart_xml(), encoding="utf-16")
            subprocess.run(
                ["schtasks", "/create", "/tn", TASK_RESTART_NAME, "/xml", str(restart_xml), "/f"],
                check=True,
                capture_output=True,
            )
        except Exception as exc:  # noqa: BLE001
            import logging

            logging.getLogger("navig.daemon").warning(
                "service: could not register the restart task: %s", exc
            )
        if start_now:
            subprocess.run(
                ["schtasks", "/run", "/tn", TASK_NAME],
                check=True,
                capture_output=True,
            )
            return True, f"Task '{TASK_NAME}' created and started"
        return True, f"Task '{TASK_NAME}' created (will start on next login)"
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode("utf-8", errors="replace") if e.stderr else str(e)
        if "acc" in err.lower() or "refus" in err.lower() or "denied" in err.lower():
            # A per-user task needs no admin rights (the XML names this user), so a refusal
            # here is a policy on this machine — never tell a standard user to "Run as
            # administrator" and then suggest the very method that just failed.
            return False, (
                f"Windows refused to create the scheduled task: {err.strip()}\n"
                "  This machine's policy blocks per-user scheduled tasks. NAVIG still works;\n"
                "  start the background service when you need it with: navig service start"
            )
        return False, f"Task Scheduler failed: {err}"


def task_scheduler_end() -> tuple[bool, str]:
    """Terminate the currently-running task instance via the Task Scheduler.

    ``schtasks /end`` signals the scheduler service to call TerminateProcess
    on the process it spawned for the task's current run.  This kills the
    supervisor (daemon.entry) process directly.  It is a no-op when no
    instance is running and succeeds (returncode 0) when the task is not
    installed.
    """
    refusal = _refuse_task_mutation("end")
    if refusal is not None:
        return refusal
    try:
        r = subprocess.run(
            ["schtasks", "/end", "/tn", TASK_NAME],
            capture_output=True,
        )
        if r.returncode != 0:
            # Task not installed or no running instance — treat as success.
            return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
        return True, f"Task '{TASK_NAME}' instance ended"
    except Exception as e:
        return False, str(e)


def task_scheduler_disable() -> tuple[bool, str]:
    """Disable the scheduled task so it cannot auto-restart the daemon.

    Call this *before* killing the daemon process so that the
    RestartOnFailure policy cannot relaunch it within the next minute.
    """
    refusal = _refuse_task_mutation("disable")
    if refusal is not None:
        return refusal
    try:
        # /change /disable prevents triggers AND RestartOnFailure from firing.
        r = subprocess.run(
            ["schtasks", "/change", "/tn", TASK_NAME, "/disable"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if r.returncode != 0:
            # Task may not exist (not installed via task scheduler).
            return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
        return True, f"Task '{TASK_NAME}' disabled"
    except Exception as e:
        return False, str(e)


def task_scheduler_enable() -> tuple[bool, str]:
    """Re-enable the scheduled task after the daemon has been (re)started."""
    refusal = _refuse_task_mutation("enable")
    if refusal is not None:
        return refusal
    try:
        r = subprocess.run(
            ["schtasks", "/change", "/tn", TASK_NAME, "/enable"],
            capture_output=True,
        )
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
        return True, f"Task '{TASK_NAME}' enabled"
    except Exception as e:
        return False, str(e)


def task_scheduler_run() -> tuple[bool, str]:
    """Start the daemon THROUGH the scheduled task, so its parent is the Task
    Scheduler service and not a CLI that exits a second later.

    Why the parent matters: a daemon Popen'd from `navig service restart` is an
    ORPHAN the moment the CLI returns, and that is the fingerprint an hourly
    process sweep on the operator's machine kills on — it took the daemon down
    twice on 2026-09-14 (`KILL pythonw.exe 118488 ppid=62344 gone`) while the
    login-boot daemon, whose parent is svchost, survived 147 sweeps. The task
    also supplies the env (`NAVIG_SERVICE`, `NAVIG_CONFIG_DIR`), the working
    directory and RestartOnFailure — the boot-time shape, from every launch path.

    The task must be ENABLED first (`schtasks /run` refuses a disabled task);
    callers that disabled it around a stop re-enable before calling this. With
    ``MultipleInstances=IgnoreNew`` a task whose previous instance Task Scheduler
    still considers running is silently ignored, so a caller must confirm the
    daemon actually came up and fall back to a direct spawn if it did not.
    """
    refusal = _refuse_task_mutation("run")
    if refusal is not None:
        return refusal
    if sys.platform != "win32":
        return False, "Task Scheduler is Windows-only"
    # The task's bootstrap pins the config home it was installed for. Running it for a
    # DIFFERENT home starts that other brain; the caller then waits on its own pid file,
    # times out and direct-spawns — two brains from one `service start`. Refuse instead,
    # so the caller's fallback starts the right one.
    task_home = task_scheduler_config_dir()
    if task_home is not None and os.path.normcase(os.path.abspath(task_home)) != os.path.normcase(
        os.path.abspath(_navig_home())
    ):
        return False, (
            f"Task '{TASK_NAME}' runs the config at {task_home}, not {_navig_home()} — "
            "not running it"
        )
    try:
        r = subprocess.run(
            ["schtasks", "/run", "/tn", TASK_NAME],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
    return True, f"Task '{TASK_NAME}' started"


def task_scheduler_restart_task_installed() -> bool | None:
    """Is the on-demand restart task registered? None = could not tell."""
    if sys.platform != "win32":
        return None
    try:
        r = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_RESTART_NAME],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.returncode == 0


def task_scheduler_ensure_restart_task() -> tuple[bool, str]:
    """Register the on-demand restart task if the daemon task exists and it does not.

    Idempotent and cheap when present (one `schtasks /query`). This is what lets an
    install that predates the restart task pick it up from `navig service start` —
    the one command every install runs — instead of waiting for a re-install.
    """
    refusal = _refuse_task_mutation("ensure-restart-task")
    if refusal is not None:
        return refusal
    if sys.platform != "win32":
        return False, "Task Scheduler is Windows-only"
    if task_scheduler_restart_task_installed() is True:
        return True, f"Task '{TASK_RESTART_NAME}' present"
    try:
        restart_xml = daemon_dir() / "navig-restart-task.xml"
        restart_xml.parent.mkdir(parents=True, exist_ok=True)
        restart_xml.write_text(_schtasks_restart_xml(), encoding="utf-16")
        r = subprocess.run(
            ["schtasks", "/create", "/tn", TASK_RESTART_NAME, "/xml", str(restart_xml), "/f"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
    return True, f"Task '{TASK_RESTART_NAME}' registered (the deck's Restart can use it now)"


def task_scheduler_run_restart() -> tuple[bool, str]:
    """Restart the daemon from OUTSIDE its process tree, via the restart task.

    The only correct way for anything inside the tree (the gateway's
    /api/daemon/restart route) to restart the daemon: `stop_running_daemon` kills
    the supervisor with `taskkill /T`, so an in-tree restarter dies mid-stop —
    measured — after disabling autostart and before re-enabling it. The task's
    process is a child of the Task Scheduler service; the tree kill cannot reach it.
    """
    refusal = _refuse_task_mutation("run-restart")
    if refusal is not None:
        return refusal
    if sys.platform != "win32":
        return False, "Task Scheduler is Windows-only"
    try:
        r = subprocess.run(
            ["schtasks", "/run", "/tn", TASK_RESTART_NAME],
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or b"").decode("utf-8", errors="replace").strip()
    return True, f"Task '{TASK_RESTART_NAME}' started"


def task_scheduler_uninstall() -> tuple[bool, str]:
    refusal = _refuse_task_mutation("uninstall")
    if refusal is not None:
        return refusal
    try:
        subprocess.run(
            ["schtasks", "/end", "/tn", TASK_NAME],
            capture_output=True,
        )
        subprocess.run(
            ["schtasks", "/delete", "/tn", TASK_NAME, "/f"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["schtasks", "/delete", "/tn", TASK_RESTART_NAME, "/f"],
            capture_output=True,  # best-effort: absent on installs older than it
        )
        return True, "Scheduled task removed"
    except subprocess.CalledProcessError as e:
        err = e.stderr.decode("utf-8", errors="replace") if e.stderr else str(e)
        return False, f"Task Scheduler uninstall failed: {err}"


# Task Scheduler reports SCHED_S_* INFORMATIONAL codes through the same
# LastTaskResult field as a real exit code, so "non-zero" does not mean "failed".
#
# 267009 (0x41301, SCHED_S_TASK_RUNNING) is the one that matters here, and it is
# not transient: Task Scheduler keeps a task in the Running state for as long as
# the process it launched is alive. The daemon is long-lived, so once the watchdog
# has actually STARTED it, LastTaskResult stays 267009 for the rest of that
# daemon's life. Measured 2026-09-04: the watchdog recovered the daemon at
# 21:05:01 (parent = svchost.exe, i.e. Task Scheduler), and `navig service status`
# then read
#
#     Task Scheduler: Installed but NOT healthy
#       ! last run FAILED (result 267009)
#
# permanently — crying wolf in exactly the case where the recovery WORKED. A row
# that reports failure on success trains the operator to ignore it, which is the
# same harm as a green light over an unknown, pointed the other way.
#
# Only codes that genuinely are not a failed run are listed. A stopped task
# (0x41306 SCHED_S_TASK_TERMINATED) and the scheduling ones stay reportable.
_TASK_RESULT_NOT_A_FAILURE = frozenset({
    None,     # could not read it — the caller reports that separately
    0,        # S_OK
    267008,   # 0x41300 SCHED_S_TASK_READY      — ready, nothing wrong
    267009,   # 0x41301 SCHED_S_TASK_RUNNING    — running right now
    267011,   # 0x41303 SCHED_S_TASK_HAS_NOT_RUN — never fired yet
    # 0x800710E0 — the trigger was REFUSED because an instance was already
    # running. That is not a failure here, it is the policy working: this task
    # sets MultipleInstancesPolicy=IgnoreNew precisely so a watchdog firing
    # cannot start a second daemon. Combined with Task Scheduler holding an
    # instance "Running" for as long as the process it launched lives, and a
    # daemon that is long-lived by design, this becomes the STEADY STATE: the
    # instance that started the daemon stays Running, and every subsequent
    # 5-minute firing is refused with this code. Measured on the operator's
    # machine 2026-09-05 — a healthy install with the uplink online reported
    # "last run FAILED (result 2147946720)" on every check.
    #
    # It is NOT listed here: 0x800710E0 is the generic ERROR_REQUEST_REFUSED, and a
    # refusal by policy or a task condition while the daemon is down must stay a
    # failure. ``task_scheduler_health`` excuses it only while an instance is Running
    # (see _TASK_RESULT_REFUSED).
})
_TASK_RESULT_REFUSED = 2147946720


def task_scheduler_health() -> dict:
    """Structured health of the autostart task — not just "does it exist".

    ``task_scheduler_status`` answers "is the task there", which is the question
    that let a broken autostart look fine: this operator's task sat at
    ``Last Result: 1`` with an EMPTY NextRunTime (a logon-only trigger that had
    already fired) while ``navig service status`` printed a cheerful
    ``Task Scheduler: Active``. The daemon was dead for two days and the daily
    check-ins with it. Same rule as ``navig doctor``: a green light over an
    unknown is worse than a red one.

    Read through PowerShell rather than ``schtasks /query /v`` on purpose —
    schtasks prints LOCALIZED field names and values (the reason
    ``commands/doctor.py`` reads only its exit status), so parsing it is a
    locale bug waiting to happen. ``Get-ScheduledTaskInfo`` returns PROPERTY
    names, which are the same in every locale.

    Returns ``{installed, last_result, next_run, enabled, can_recover, problems[]}``.
    Never raises; on any failure it reports ``installed=None`` (unknown), which
    callers must render as a warning rather than as health. Only a confirmed
    "no such task" (``ObjectNotFound``) reports ``installed=False``.
    """
    out: dict = {
        "installed": None, "last_result": None, "next_run": None,
        "enabled": None, "can_recover": None, "problems": [],
    }
    if sys.platform != "win32":
        return out
    try:
        ps = (
            f"$ErrorActionPreference='Stop';"
            # Only ObjectNotFound means "not installed". Access denied, a stopped
            # Schedule service or a failing cmdlet is UNKNOWN — reading those as
            # absent printed "Not installed / Fix: navig service install".
            f"try{{$t=Get-ScheduledTask -TaskName '{TASK_NAME}'}}"
            f"catch{{if($_.CategoryInfo.Category -eq 'ObjectNotFound')"
            f"{{[pscustomobject]@{{missing=$true}}|ConvertTo-Json -Compress;exit 0}};throw}};"
            f"$i=$t|Get-ScheduledTaskInfo;"
            f"[pscustomobject]@{{"
            f"last=$i.LastTaskResult;"
            f"state=[string]$t.State;"
            f"next=$(if($i.NextRunTime){{$i.NextRunTime.ToString('o')}}else{{''}});"
            # A DISABLED task still reports a NextRunTime -- Windows computes the
            # schedule regardless of whether it will act on it. Without this field the
            # health headline read "Healthy (watchdog re-checks, next 18:20)" for a task
            # that was switched off, with "installed but DISABLED" demoted to a detail
            # line underneath. Observed on the operator's own machine.
            f"enabled=[bool]$t.Settings.Enabled;"
            f"reps=@($t.Triggers|Where-Object{{$_.Repetition.Interval}}).Count"
            f"}}|ConvertTo-Json -Compress"
        )
        # console_encoding(), not text=True: powershell writes the console code
        # page while text mode decodes with the ANSI one, so a task name or path
        # with a non-ASCII character would mojibake. Same convention as
        # task_scheduler_status below; enforced by
        # tests/quality/test_console_subprocess_encoding.py.
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            encoding=console_encoding(),
            errors="replace",
            timeout=20,
        )
        if r.returncode != 0:
            # A failed CIM query is not proof of absence: a network logon (SSH) or a
            # locked-down machine gets "Cannot connect to CIM server. Access denied"
            # for a task that exists - measured on a clean Windows 11 VM, where
            # `navig service status` said "Not installed" beside a Ready task. Ask
            # schtasks, whose EXIT CODE (not its localised text) answers "does it exist".
            q = subprocess.run(
                ["schtasks", "/query", "/tn", TASK_NAME],
                capture_output=True,
                encoding=console_encoding(),
                errors="replace",
                timeout=20,
            )
            if q.returncode != 0:
                # schtasks' exit code is the verdict; the CIM text above only explains why
                # it had to be asked, so it does not belong in the operator's "problems".
                out["problems"].append("not installed")
                out["installed"] = False
                return out
            reason = next((ln.strip() for ln in (r.stderr or "").splitlines() if ln.strip()), "")
            out["installed"] = None
            out["problems"].append(
                "installed, but its run history could not be read here"
                + (f" ({reason[:120]})" if reason else "")
            )
            return out
        data = json.loads((r.stdout or "{}").strip() or "{}")
    except Exception as exc:  # noqa: BLE001
        out["problems"].append(f"could not read the task ({exc})")
        return out

    if data.get("missing"):
        out["problems"].append("not installed")
        out["installed"] = False
        return out

    out["installed"] = True
    out["last_result"] = data.get("last")
    out["next_run"] = data.get("next") or None
    # `enabled` is absent only from an older/partial reply; treat that as "assume on"
    # rather than inventing a failure, since every other field still means something.
    out["enabled"] = bool(data.get("enabled", True))
    # It can only bring a dead daemon back if it is ENABLED and still going to fire.
    # Leaving `enabled` out of this is what let a switched-off task read as Healthy.
    out["can_recover"] = (
        out["enabled"] and bool(out["next_run"]) and int(data.get("reps") or 0) > 0
    )
    if not out["enabled"]:
        # First, because it outranks the rest: a disabled task will not fire at all,
        # so its NextRunTime and repetition are describing something that cannot happen.
        out["problems"].append(
            "DISABLED — it will not fire, so it cannot start or recover the daemon "
            "(re-enable with: navig service start)"
        )
    refused_by_ignore_new = (
        out["last_result"] == _TASK_RESULT_REFUSED
        # An older reply carries no state; keep the measured steady-state behaviour.
        and str(data.get("state", "Running")).lower() == "running"
    )
    if out["last_result"] not in _TASK_RESULT_NOT_A_FAILURE and not refused_by_ignore_new:
        out["problems"].append(f"last run FAILED (result {out['last_result']})")
    if not out["next_run"]:
        out["problems"].append("no next run scheduled — it cannot restart a dead daemon")
    elif not out["can_recover"] and out["enabled"]:
        out["problems"].append("no repeating trigger — it only fires once")
    return out


def _task_xml_enabled(xml_text: str) -> bool | None:
    """Read ``<Settings><Enabled>`` out of a Task Scheduler task definition.

    Returns ``None`` when the document cannot be parsed or carries no such element
    -- "I could not look", which the caller must NOT render as healthy.

    Deliberately scoped to the ``Settings`` element: each ``<Trigger>`` carries its
    OWN ``<Enabled>``, so a naive "first Enabled element" read reports a trigger's
    state as the task's.
    """
    from xml.etree import ElementTree

    try:
        # S314 (prefer defusedxml): the input is the stdout of schtasks.exe, a local
        # Windows system binary -- not network or user data. XXE does not apply:
        # xml.etree resolves no external entities and raises on undefined ones.
        # chr(0xFEFF) strips the BOM schtasks emits with its UTF-16 declaration.
        root = ElementTree.fromstring(xml_text.lstrip(chr(0xFEFF)))  # noqa: S314
    except ElementTree.ParseError:
        return None
    for element in root.iter():
        # Tags arrive namespace-qualified ({...}Settings); compare on the local name.
        if element.tag.rsplit("}", 1)[-1] != "Settings":
            continue
        for child in element:
            if child.tag.rsplit("}", 1)[-1] == "Enabled":
                return (child.text or "").strip().lower() == "true"
        # A <Settings> block with NO <Enabled> child means ENABLED. Windows omits the
        # element when it holds the schema default (true) and writes it out only to
        # say `false` -- verified against the operator's real task, which carried
        # `<Enabled>false</Enabled>` while disabled and dropped the element entirely
        # once re-enabled. Treating "absent" as unreadable would report every HEALTHY
        # install as "state could not be read", i.e. swap one dishonest answer for
        # another.
        return True
    return None


def task_scheduler_config_dir() -> Path | None:
    """The ``NAVIG_CONFIG_DIR`` the installed daemon task bakes into its bootstrap.

    ``TASK_NAME`` is one machine-level object, but its bootstrap pins the config home it
    was installed for (:func:`_task_env_setup`). A CLI running against ANOTHER home (a
    portable config) that runs this task starts the install-time brain, waits on its own
    pid file, times out, and direct-spawns a second one. Callers compare this with
    :func:`_navig_home` before using the task.

    ``None`` = could not tell: not Windows, not installed, unreadable, or a legacy task
    whose bootstrap bakes no home.
    """
    if sys.platform != "win32":
        return None
    from xml.etree import ElementTree

    try:
        result = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME, "/xml", "ONE"],
            capture_output=True,
            encoding=console_encoding(),
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        # S314: schtasks.exe output, a local system binary — see _task_xml_enabled.
        root = ElementTree.fromstring((result.stdout or "").lstrip(chr(0xFEFF)))  # noqa: S314
    except ElementTree.ParseError:
        return None
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "Arguments":
            continue
        m = re.search(r"os\.environ\['NAVIG_CONFIG_DIR'\]='([^']*)'", element.text or "")
        if m:
            return Path(m.group(1))
    return None


def task_scheduler_enabled_state() -> tuple[bool | None, bool | None, str]:
    """Tri-state read of the autostart task: ``(enabled, installed, detail)``.

    ``enabled`` is ``True``/``False``, or ``None`` when the answer could not be
    established (not installed, or the definition could not be parsed).
    ``installed`` is ``False`` when the task does not exist and ``None`` when even
    that could not be determined.

    Split out of ``task_scheduler_status`` because a caller that wants to REPAIR a
    disabled task must be able to tell "disabled" from "absent" and from "I could
    not look" -- collapsing all three into one ``False`` is how a repair path ends
    up warning about a task the operator never installed. Matching on the human
    message to recover that distinction would be a locale bug waiting to happen.
    """
    try:
        result = subprocess.run(
            ["schtasks", "/query", "/tn", TASK_NAME, "/xml", "ONE"],
            capture_output=True,
            encoding=console_encoding(),
            errors="replace",
        )
        if result.returncode != 0:
            # NB: _summary_line is nested inside the status renderer, not importable here.
            raw = (result.stderr or result.stdout or "").strip()
            detail = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
            return None, False, detail or "not installed - install it with: navig service install"

        enabled = _task_xml_enabled(result.stdout or "")
        if enabled is None:
            # Could-not-verify is NOT healthy. Say so rather than showing Active.
            return None, True, "installed, but its enabled-state could not be read"
        if not enabled:
            return False, True, (
                "installed but DISABLED - it will not start the daemon at logon. "
                "Re-enable it with: navig service start"
            )
        return True, True, "enabled - starts the daemon at logon"
    except Exception as e:  # noqa: BLE001 - a status probe must never raise
        return None, None, f"could not query Task Scheduler: {e}"


def task_scheduler_status() -> tuple[bool, str]:
    """Report whether the autostart task will actually fire.

    Returns ``(enabled, detail)``. ``status()`` derives its Active / Inactive headline
    from :func:`task_scheduler_health`, not from this boolean; this function feeds the
    Detail line and other callers that need a yes/no answer.

    **This used to be ``running = "running" in stdout.lower()``** over
    ``schtasks /query /v``. That output contains the FIELD LABEL
    ``Repeat: Stop If Still Running:`` for every task ever queried, so the check was
    unconditionally True: ``navig service status`` printed "Task Scheduler: Active"
    for a task whose own ``Status:`` field read ``Disabled``. Measured on the
    operator's machine 2026-09-04 -- their daemon had no autostart at all, the task
    had last exited 1, and the status command said everything was fine. A green light
    over an unknown is worse than a red one: it tells you not to look.

    The unit test that covered it fed ``stdout="Status: Running"`` -- a synthetic
    string that real ``schtasks`` never emits -- so the fake agreed with the bug.

    Reads the task XML rather than the human-readable dump because field labels AND
    their values are localised by Windows, while the XML schema's element names are
    not: a substring check for "Disabled" would pass on an English box and silently
    fail everywhere else.
    """
    enabled, _installed, detail = task_scheduler_enabled_state()
    # Anything but a definite True is NOT healthy -- "could not look" included.
    return enabled is True, detail


# ---------------------------------------------------------------------------
# systemd backend (Linux)
# ---------------------------------------------------------------------------


def has_systemd() -> bool:
    """True when systemd is actually supervising this boot, not merely installed.

    ``systemctl`` on the PATH is not enough: a container image, a WSL2 distro without
    ``systemd=true`` and a chroot all ship the binary while PID 1 is something else, and
    ``systemctl enable/start`` there fails with "System has not been booted with systemd
    as init system". ``/run/systemd/system`` exists only when systemd is running.
    """
    if shutil.which("systemctl") is None:
        return False
    return _systemd_is_running()


def _systemd_is_running() -> bool:
    """``/run/systemd/system`` exists only while systemd is PID 1 of this boot.

    Factored out so the answer can be pinned in a test without a container.
    """
    return Path("/run/systemd/system").is_dir()


# Where a distro package installs units (`navig-agent@.service` comes from the `navig`
# Debian package, apps/os/linux/debian/navig/).
_SYSTEMD_UNIT_DIRS = ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")


def managed_systemd_unit() -> str | None:
    """The system unit that supervises THIS user's daemon, when a package installed one.

    The Debian packages ship a template, ``navig-agent@.service`` (``User=%i``), enabled
    per owner as ``navig-agent@<user>.service``. When that instance exists, systemd owns
    the daemon's lifecycle and every start/stop/restart must go THROUGH it: a daemon
    killed behind systemd's back and respawned by hand is one systemd no longer
    supervises, and a stop that escalates to SIGKILL reads as a failure that
    ``Restart=on-failure`` immediately undoes.

    ``NAVIG_SERVICE_UNIT`` (set by the unit itself) names it outright.
    """
    if not sys.platform.startswith("linux") or not has_systemd():
        return None
    named = os.environ.get("NAVIG_SERVICE_UNIT", "").strip()
    if named:
        return named if named.endswith(".service") else f"{named}.service"
    if not any((Path(d) / f"{SYSTEMD_UNIT}@.service").is_file() for d in _SYSTEMD_UNIT_DIRS):
        return None
    try:
        import getpass

        user = getpass.getuser()
    except Exception:  # noqa: BLE001 — no resolvable user, no instance to name
        return None
    unit = f"{SYSTEMD_UNIT}@{user}.service"
    for probe in ("is-enabled", "is-active"):
        try:
            r = subprocess.run(
                ["systemctl", probe, unit], capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode == 0:
            return unit
    return None


def managed_user_systemd_unit() -> str | None:
    """The PER-USER unit (``systemctl --user``) that supervises this daemon, if any.

    ``navig service install`` without root writes exactly this unit
    (``~/.config/systemd/user/navig-agent.service``, see :func:`_systemd_unit_path`), and
    the outpost brain runs under it. :func:`managed_systemd_unit` only knows the packaged
    SYSTEM template, so a restart there fell back to a direct spawn: measured 2026-10-25,
    ``navig service restart`` killed the unit's daemon and respawned one by hand
    (parent pid 1), leaving ``navig-agent.service`` inactive — an unsupervised brain that
    survives only until the next logout or reboot.
    """
    if not sys.platform.startswith("linux") or not has_systemd():
        return None
    # Path computed here, not via _systemd_unit_path(): that helper creates the directory.
    if not (Path.home() / ".config" / "systemd" / "user" / f"{SYSTEMD_UNIT}.service").is_file():
        return None
    unit = f"{SYSTEMD_UNIT}.service"
    for probe in ("is-enabled", "is-active"):
        try:
            r = subprocess.run(
                ["systemctl", "--user", probe, unit], capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if r.returncode == 0:
            return unit
    return None


def supervising_systemd_unit() -> tuple[str, bool] | None:
    """``(unit, user_scope)`` for whichever systemd unit owns this daemon, or None.

    The packaged system instance wins (it is what the Debian packages install); a per-user
    unit is the other way navig supervises itself. start/stop/restart go through this so
    they never kill a supervised daemon and respawn it behind systemd's back.
    """
    unit = managed_systemd_unit()
    if unit:
        return unit, False
    unit = managed_user_systemd_unit()
    if unit:
        return unit, True
    return None


def systemd_unit_action(
    unit: str, action: str, timeout: float = 90.0, *, user: bool = False,
) -> tuple[bool, str]:
    """``systemctl [--user] <action> <unit>`` without an interactive password prompt.

    The ``navig`` package ships a polkit rule letting a user manage their OWN instance;
    without it this fails fast instead of hanging on a prompt, and says what to run.
    A per-user unit needs no privilege, so its fallback hint carries no ``sudo``.
    """
    scope = ["--user"] if user else []
    shown = f"systemctl {'--user ' if user else ''}{action} {unit}"
    try:
        r = subprocess.run(
            ["systemctl", *scope, "--no-ask-password", action, unit],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"{shown} did not finish within {timeout:g}s"
    except OSError as e:
        return False, str(e)
    if r.returncode == 0:
        return True, shown
    lines = (r.stderr or r.stdout or "").strip().splitlines()
    reason = lines[-1] if lines else f"exit {r.returncode}"
    return False, f"{reason} — run: {shown if user else 'sudo ' + shown}"


def _systemd_unit_path(user: bool = False) -> Path:
    """Path to the systemd unit file."""
    if user:
        config_dir = Path.home() / ".config" / "systemd" / "user"
        config_dir.mkdir(parents=True, exist_ok=True)
        return config_dir / f"{SYSTEMD_UNIT}.service"
    return Path(f"/etc/systemd/system/{SYSTEMD_UNIT}.service")


def _systemd_unit_content(user: bool = False) -> str:
    """Generate a systemd unit file for the NAVIG agent daemon."""
    python = _python_exe()
    home = str(_navig_home())
    log_path = str(_log_dir() / "daemon.log")

    unit = f"""[Unit]
Description=NAVIG Agent Daemon
Documentation=https://github.com/navig-run/core
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
ExecStart={python} -m navig.daemon.entry
WorkingDirectory={home}
Restart=on-failure
RestartSec=10
StandardOutput=append:{log_path}
StandardError=append:{log_path}
Environment=NAVIG_SERVICE=1
Environment=NAVIG_CONFIG_DIR={home}
Environment=NAVIG_HOME={home}
"""
    if not user:
        import getpass

        username = getpass.getuser()
        unit += f"User={username}\n"
        unit += f"Group={username}\n"
        unit += "".join(f"Environment={key}={value}\n" for key, value in _pinned_state_dirs())

    unit += """
[Install]
WantedBy="""
    unit += "default.target\n" if user else "multi-user.target\n"
    return unit


def _pinned_state_dirs() -> list[tuple[str, str]]:
    """Data/log/cache dirs a SYSTEM unit must pin to what the installing shell resolves.

    Under systemd as root, ``paths._is_system_service()`` is true (INVOCATION_ID + uid 0),
    so an unpinned daemon writes /var/lib/navig, /var/log/navig and /var/cache/navig while
    root's own ``navig`` reads ~/.navig/data and ~/.local/state/navig/logs: on a root VPS
    the CLI and the watcher it installed never saw the same store or logs (reproduced on
    Ubuntu 24.04). The unit already pins NAVIG_CONFIG_DIR; these complete the set. Skipped
    when the installer itself runs as a system service: its resolution IS the service's.
    """
    if paths._is_system_service():
        return []
    return [
        ("NAVIG_DATA_DIR", str(paths.data_dir())),
        ("NAVIG_LOG_DIR", str(paths.log_dir())),
        ("NAVIG_CACHE_DIR", str(paths.cache_dir())),
    ]


def _current_user() -> str:
    import getpass

    return getpass.getuser()


def _enable_linger() -> str | None:
    """Enable lingering for this user; ``None`` on success, else the reason it failed.

    Without linger a USER unit stops at logout and does not start at boot: on a VPS that
    is "the watcher dies when you close SSH". The return code used to be ignored.
    """
    try:
        proc = subprocess.run(["loginctl", "enable-linger", _current_user()], capture_output=True)
    except OSError as exc:
        return f"lingering could not be enabled ({exc})"
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        return f"lingering could not be enabled ({err or f'exit {proc.returncode}'})"
    return None


def systemd_install(start_now: bool = True) -> tuple[bool, str]:
    """Install the daemon as a systemd service."""
    managed = managed_systemd_unit()
    if managed:
        # A second, per-user unit would run a second daemon against the same config dir
        # and the two would fight over the port and the pid file.
        return True, f"Already managed by the system unit {managed} (installed by the navig package)"
    _ensure_dirs()

    # Decide: system-wide (needs root) or user service
    use_sudo = is_admin()
    user_mode = not use_sudo

    unit_path = _systemd_unit_path(user=user_mode)
    unit_content = _systemd_unit_content(user=user_mode)

    try:
        if user_mode:
            # User-level service — no sudo needed
            atomic_write_text(unit_path, unit_content)
            subprocess.run(
                ["systemctl", "--user", "daemon-reload"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["systemctl", "--user", "enable", SYSTEMD_UNIT],
                check=True,
                capture_output=True,
            )
            # Lingering keeps a user service running after logout and starts it at boot.
            linger_warning = _enable_linger()
            note = (
                f" -- WARNING: {linger_warning}; it stops when you log out and will not start "
                f"at boot. Fix: sudo loginctl enable-linger {_current_user()}"
                if linger_warning
                else ""
            )
            if start_now:
                subprocess.run(
                    ["systemctl", "--user", "start", SYSTEMD_UNIT],
                    check=True,
                    capture_output=True,
                )
                return True, f"User service '{SYSTEMD_UNIT}' installed and started{note}"
            return True, f"User service '{SYSTEMD_UNIT}' installed (not started){note}"
        else:
            # System-wide service — running as root
            atomic_write_text(unit_path, unit_content)
            subprocess.run(
                ["systemctl", "daemon-reload"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["systemctl", "enable", SYSTEMD_UNIT],
                check=True,
                capture_output=True,
            )
            if start_now:
                subprocess.run(
                    ["systemctl", "start", SYSTEMD_UNIT],
                    check=True,
                    capture_output=True,
                )
                return True, f"System service '{SYSTEMD_UNIT}' installed and started"
            return True, f"System service '{SYSTEMD_UNIT}' installed (not started)"

    except subprocess.CalledProcessError as e:
        err = e.stderr.decode("utf-8", errors="replace") if e.stderr else str(e)
        return False, f"systemd install failed: {err}"
    except PermissionError:
        return False, (
            "Permission denied writing unit file. "
            "Run with sudo for system-wide install, or it will use user mode."
        )


def systemd_uninstall() -> tuple[bool, str]:
    """Remove the systemd service."""
    try:
        # Try system-wide first, then user
        system_unit = _systemd_unit_path(user=False)
        user_unit = _systemd_unit_path(user=True)

        if system_unit.exists() and is_admin():
            subprocess.run(["systemctl", "stop", SYSTEMD_UNIT], capture_output=True)
            subprocess.run(["systemctl", "disable", SYSTEMD_UNIT], capture_output=True)
            system_unit.unlink(missing_ok=True)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
            return True, f"System service '{SYSTEMD_UNIT}' removed"
        elif user_unit.exists():
            subprocess.run(["systemctl", "--user", "stop", SYSTEMD_UNIT], capture_output=True)
            subprocess.run(["systemctl", "--user", "disable", SYSTEMD_UNIT], capture_output=True)
            user_unit.unlink(missing_ok=True)
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            return True, f"User service '{SYSTEMD_UNIT}' removed"
        else:
            return False, f"No systemd unit found for '{SYSTEMD_UNIT}'"
    except Exception as e:
        return False, f"systemd uninstall failed: {e}"


def systemd_status() -> tuple[bool, str]:
    """Check systemd service status."""
    try:
        managed = managed_systemd_unit()
        if managed:
            active = subprocess.run(
                ["systemctl", "is-active", managed], capture_output=True, text=True,
            )
            detail = subprocess.run(
                ["systemctl", "status", managed, "--no-pager", "-l"],
                capture_output=True,
                text=True,
            )
            if active.returncode == 0:
                return True, detail.stdout.strip()
            return False, f"{managed} is {active.stdout.strip() or 'not active'}"
        # Try system-wide first
        result = subprocess.run(
            ["systemctl", "is-active", SYSTEMD_UNIT],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            detail = subprocess.run(
                ["systemctl", "status", SYSTEMD_UNIT, "--no-pager", "-l"],
                capture_output=True,
                text=True,
            )
            return True, detail.stdout.strip()

        # Try user service
        result = subprocess.run(
            ["systemctl", "--user", "is-active", SYSTEMD_UNIT],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            detail = subprocess.run(
                ["systemctl", "--user", "status", SYSTEMD_UNIT, "--no-pager", "-l"],
                capture_output=True,
                text=True,
            )
            return True, detail.stdout.strip()

        return False, "Service is not active"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# launchd backend (macOS)
# ---------------------------------------------------------------------------
#
# macOS had NO autostart at all: detect_best_method() returned "manual" there, so
# `navig service install` failed and install.sh's "launchd on macOS" comment
# described a backend that did not exist. A per-user LaunchAgent is the macOS
# equivalent of the systemd --user unit: no admin rights, starts at login,
# restarted by launchd if it dies (KeepAlive SuccessfulExit=false — a clean
# `navig service stop` exit is NOT restarted).
#
# Verified only by the pure tests here and the public Portability workflow
# (macos-latest); there is no Apple hardware on the maintainer's machine.


def has_launchd() -> bool:
    """launchd is the service manager on every macOS."""
    return sys.platform == "darwin" and shutil.which("launchctl") is not None


def _launchd_plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def _launchd_domain() -> str:
    """The per-user GUI domain `launchctl bootstrap` targets (gui/<uid>)."""
    return f"gui/{os.getuid()}" if hasattr(os, "getuid") else "gui/501"


def _launchd_plist_content() -> str:
    """The LaunchAgent plist — same command, env and log as the systemd unit."""
    from xml.sax.saxutils import escape

    python = escape(_python_exe())
    home = escape(str(_navig_home()))
    log_path = escape(str(_log_dir() / "daemon.log"))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{LAUNCHD_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{python}</string>
    <string>-m</string>
    <string>navig.daemon.entry</string>
  </array>
  <key>WorkingDirectory</key><string>{home}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>NAVIG_SERVICE</key><string>1</string>
    <key>NAVIG_CONFIG_DIR</key><string>{home}</string>
    <key>NAVIG_HOME</key><string>{home}</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key><false/>
  </dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>{log_path}</string>
  <key>StandardErrorPath</key><string>{log_path}</string>
  <key>ProcessType</key><string>Background</string>
</dict>
</plist>
"""


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def launchd_install(start_now: bool = True) -> tuple[bool, str]:
    """Install the daemon as a per-user LaunchAgent."""
    _ensure_dirs()
    plist = _launchd_plist_path()
    try:
        plist.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(plist, _launchd_plist_content())
        domain = _launchd_domain()
        # Re-install is idempotent: boot out any previous load first (ignore "not loaded").
        _launchctl("bootout", f"{domain}/{LAUNCHD_LABEL}")
        if start_now:
            r = _launchctl("bootstrap", domain, str(plist))
            if r.returncode != 0:
                return False, f"launchctl bootstrap failed: {(r.stderr or r.stdout).strip()}"
            return True, f"LaunchAgent '{LAUNCHD_LABEL}' installed and started"
        return True, f"LaunchAgent '{LAUNCHD_LABEL}' installed (starts at next login)"
    except Exception as e:  # noqa: BLE001
        return False, f"launchd install failed: {e}"


def launchd_uninstall() -> tuple[bool, str]:
    """Stop and remove the LaunchAgent."""
    plist = _launchd_plist_path()
    if not plist.exists():
        return False, f"No LaunchAgent found for '{LAUNCHD_LABEL}'"
    try:
        _launchctl("bootout", f"{_launchd_domain()}/{LAUNCHD_LABEL}")
        plist.unlink(missing_ok=True)
        return True, f"LaunchAgent '{LAUNCHD_LABEL}' removed"
    except Exception as e:  # noqa: BLE001
        return False, f"launchd uninstall failed: {e}"


def launchd_installed() -> bool:
    """A LaunchAgent plist is on disk (it may be loaded or not)."""
    return has_launchd() and _launchd_plist_path().exists()


def launchd_start() -> tuple[bool, str]:
    """Start the installed agent THROUGH launchd.

    After a clean `navig service stop` the agent stays loaded but stopped
    (KeepAlive SuccessfulExit=false), so a later start must go back through
    launchd — a directly spawned daemon is one launchd neither owns nor
    restarts. Bootstrap first when the agent is not loaded, then kickstart.
    """
    plist = _launchd_plist_path()
    if not plist.exists():
        return False, "LaunchAgent not installed"
    domain = _launchd_domain()
    try:
        if _launchctl("print", f"{domain}/{LAUNCHD_LABEL}").returncode != 0:
            r = _launchctl("bootstrap", domain, str(plist))
            if r.returncode != 0:
                return False, f"launchctl bootstrap failed: {(r.stderr or r.stdout).strip()}"
        r = _launchctl("kickstart", f"{domain}/{LAUNCHD_LABEL}")
        if r.returncode != 0:
            return False, f"launchctl kickstart failed: {(r.stderr or r.stdout).strip()}"
        return True, f"LaunchAgent '{LAUNCHD_LABEL}' started"
    except Exception as e:  # noqa: BLE001
        return False, f"launchd start failed: {e}"


def launchd_status() -> tuple[bool, str]:
    """(loaded-and-running, detail) from `launchctl print`."""
    if not _launchd_plist_path().exists():
        return False, "LaunchAgent not installed"
    r = _launchctl("print", f"{_launchd_domain()}/{LAUNCHD_LABEL}")
    if r.returncode != 0:
        return False, "LaunchAgent installed but not loaded"
    running = any(line.strip().startswith("state = running") for line in r.stdout.splitlines())
    pid = next((line.split("=", 1)[1].strip() for line in r.stdout.splitlines()
                if line.strip().startswith("pid =")), None)
    return running, f"state: {'running' if running else 'not running'}" + (f" (pid {pid})" if pid else "")


def managed_launchd_job() -> str | None:
    """The LaunchAgent label when launchd OWNS this daemon — loaded, not merely installed.

    The macOS counterpart of :func:`supervising_systemd_unit`. A plist on disk that is
    not loaded supervises nothing, so this answers None and lifecycle code takes the
    direct path — exactly as it does on a Linux box with no unit.
    """
    if not has_launchd() or not _launchd_plist_path().exists():
        return None
    try:
        r = _launchctl("print", f"{_launchd_domain()}/{LAUNCHD_LABEL}")
    except Exception:  # noqa: BLE001
        return None
    return LAUNCHD_LABEL if r.returncode == 0 else None


def supervising_launchd_job() -> str | None:
    """Reads like its systemd twin: the label that supervises this daemon, or None."""
    return managed_launchd_job()


def _launchd_failure(r: subprocess.CompletedProcess, shown: str) -> str:
    """The one-line reason from a failed launchctl call, plus the command to run by hand."""
    lines = (getattr(r, "stderr", "") or getattr(r, "stdout", "") or "").strip().splitlines()
    reason = lines[-1] if lines else f"exit {r.returncode}"
    return f"{reason} — run: {shown}"


def launchd_job_action(action: str) -> tuple[bool, str]:
    """``start`` / ``stop`` / ``restart`` a loaded LaunchAgent THROUGH launchctl.

    The mapping is launchd's, not an imitation of systemd:

    - ``stop`` is ``bootout``. A job with ``KeepAlive`` cannot be stopped by killing its
      process — launchd respawns it within a second, so a ``kill`` reads as a failed
      stop. Unloading is the only stop launchd honors; the plist stays on disk (that is
      what ``navig service uninstall`` removes) and ``start`` loads it again.
    - ``restart`` is ``kickstart -k``: launchd kills and respawns the job itself, outside
      the daemon's process tree, so asking for a restart from INSIDE the daemon works.
    - ``start`` reloads an unloaded plist (``bootstrap``), then kickstarts it.
    """
    if action not in ("start", "stop", "restart"):
        return False, f"unknown launchd action {action!r}"
    if not has_launchd():
        return False, "launchd is only available on macOS"
    plist = _launchd_plist_path()
    if not plist.exists():
        return False, "LaunchAgent not installed"
    domain = _launchd_domain()
    target = f"{domain}/{LAUNCHD_LABEL}"
    shown = f"launchctl {action} {target}"
    try:
        if action == "stop":
            shown = f"launchctl bootout {target}"
            r = _launchctl("bootout", target)
        elif action == "restart":
            shown = f"launchctl kickstart -k {target}"
            r = _launchctl("kickstart", "-k", target)
        else:
            if _launchctl("print", target).returncode != 0:
                shown = f"launchctl bootstrap {domain} {plist}"
                r = _launchctl("bootstrap", domain, str(plist))
                if r.returncode != 0:
                    return False, _launchd_failure(r, shown)
            shown = f"launchctl kickstart {target}"
            r = _launchctl("kickstart", target)
    except subprocess.TimeoutExpired:
        return False, f"{shown} did not finish in time"
    except OSError as e:
        return False, str(e)
    if r.returncode == 0:
        return True, shown
    return False, _launchd_failure(r, shown)


# ---------------------------------------------------------------------------
# Unified API
# ---------------------------------------------------------------------------


def detect_best_method() -> str:
    """Pick the best available installation method for the current platform."""
    if sys.platform == "darwin":
        return "launchd" if has_launchd() else "manual"
    if sys.platform != "win32":
        # Linux
        if has_systemd():
            return "systemd"
        return "manual"
    # Windows
    if has_nssm() and is_admin():
        return "nssm"
    return "task"


#: The kernel's version file (POSIX only) — a constant so a test can supply its own.
_PROC_VERSION_PATH = Path("/proc/version")


def manual_supervision_hint() -> str:
    """What the operator can do when no supported service manager is running.

    WSL2 and container hosts reach `method == "manual"` while the platform looks like
    plain Linux, so the advice names the platform-specific way to get a supervisor back
    instead of only suggesting a supervisor the host cannot run.
    """
    if sys.platform == "win32":
        return '\nOn Windows, enable the Task Scheduler backend: navig service install --method task'
    if sys.platform == "darwin":
        return (
            "\nlaunchctl was not found, which a normal macOS always has — "
            "check PATH before relying on launchd."
        )
    proc_version = _PROC_VERSION_PATH
    if proc_version.exists():
        try:
            version = proc_version.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            version = ""
        if "microsoft" in version:
            return (
                "\nThis looks like WSL: enable systemd in /etc/wsl.conf "
                "([boot] systemd=true), restart WSL, then re-run navig service install."
            )
    return (
        "\nsystemd is not running here (a container or a chroot host): run the daemon "
        "under your own supervisor (supervisord, s6, tini) with: python -m navig.daemon.entry"
    )


def install(method: str | None = None, start_now: bool = True) -> tuple[bool, str]:
    """Install NAVIG daemon as a persistent service."""
    if method is None:
        method = detect_best_method()
    else:
        method = method.strip().lower()
    if method == "nssm":
        if not has_nssm():
            return (
                False,
                "NSSM not found. Install from https://nssm.cc/download or use --method task",
            )
        if not is_admin():
            return (
                False,
                "NSSM requires administrator privileges. Run as admin or use --method task",
            )
        return nssm_install(start_now)
    elif method == "task":
        return task_scheduler_install(start_now)
    elif method == "systemd":
        if sys.platform == "win32":
            return False, "systemd is not available on Windows. Use 'nssm' or 'task'"
        if not has_systemd():
            return False, "systemd not found on this system"
        return systemd_install(start_now)
    elif method == "launchd":
        if not has_launchd():
            return False, "launchd is only available on macOS"
        return launchd_install(start_now)
    elif method == "manual":
        return False, (
            "No supported service manager found.\n"
            "Run manually: python -m navig.daemon.entry\n"
            "Or create a systemd/supervisor unit pointing at that command."
            f"{manual_supervision_hint()}"
        )
    else:
        return False, f"Unknown method: {method}. Use 'nssm', 'task', 'systemd' or 'launchd'"


def uninstall(method: str | None = None) -> tuple[bool, str]:
    """Remove NAVIG daemon service."""
    if method is not None:
        method = method.strip().lower()

    if method == "nssm":
        return nssm_uninstall()
    if method == "task":
        return task_scheduler_uninstall()
    if method == "systemd":
        return systemd_uninstall()
    if method == "launchd":
        return launchd_uninstall()

    # Auto mode: uninstall any known backend that might be installed,
    # instead of relying on a single best-method detection.
    attempts: list[tuple[str, tuple[bool, str]]] = []
    if sys.platform == "win32":
        if has_nssm():
            attempts.append(("nssm", nssm_uninstall()))
        attempts.append(("task", task_scheduler_uninstall()))
    else:
        if has_systemd():
            attempts.append(("systemd", systemd_uninstall()))
        if has_launchd():
            attempts.append(("launchd", launchd_uninstall()))

    successes = [f"{backend}: {msg}" for backend, (ok, msg) in attempts if ok]
    if successes:
        return True, "\n".join(successes)

    if method is None and attempts:
        failures = [f"{backend}: {msg}" for backend, (_ok, msg) in attempts]
        return False, "No installed service backend could be removed.\n" + "\n".join(failures)

    if method is None:
        return False, "No supported service backend found"
    return False, f"Unknown method: {method}"


def _child_is_live(pid: object, create_time: object = None) -> bool | None:
    """Is the child's pid a running process NOW — True / False / None (could not tell).

    state.json is a snapshot written at boot and after a restart, never in
    between, so its ``alive`` flag is what was true THEN. A child that died and
    sits in its restart back-off carries ``alive: True`` and a dead pid.

    ``create_time`` (recorded by the supervisor when it spawned the child) is the
    identity check: a dead child's pid recycled by an unrelated process is still
    "running", so a creation time that does not match answers False.
    """
    try:
        pid_i = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if pid_i <= 0:
        return None
    try:
        import psutil  # type: ignore[import-untyped]
    except ImportError:
        return None
    try:
        proc = psutil.Process(pid_i)
        if not (proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE):
            return False
        if create_time is not None:
            try:
                expected = float(create_time)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return True  # an unreadable marker is no evidence of a different process
            if abs(proc.create_time() - expected) > 1.0:
                return False  # the pid was recycled by another process
        return True
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return None  # AccessDenied: an elevated daemon seen from a plain shell


def _launched_by_line(daemon: object, pid: int) -> str:
    """One line naming the daemon's parent — and warning when there is none.

    A daemon with no living parent is orphan-shaped: an hourly process sweep on
    the operator's machine killed that shape twice on 2026-09-14. Every launch
    path now relaunches through the scheduled task, so seeing "orphan" here
    means an older daemon (or a fallback spawn) — restart it.
    """
    parent_of = getattr(daemon, "parent_of", None)
    info = parent_of(pid) if callable(parent_of) else {"shape": "unknown"}
    shape = info.get("shape")
    name = info.get("name") or "?"
    if shape == "service":
        return f"  Launched by: {name} (pid={info.get('ppid')}) — the service/task; a living parent"
    if shape == "orphan":
        return (
            f"  Launched by: NOBODY — parent pid {info.get('ppid')} is gone (a detached spawn). "
            "Orphan-shaped: process sweeps kill this. Relaunch through the task: navig service restart"
        )
    if shape == "process":
        return f"  Launched by: {name} (pid={info.get('ppid')}) — alive; the daemon lives while it does"
    return "  Launched by: unknown (could not read the parent)"


def _daemon_vitals(state: dict, daemon: object) -> list[str]:
    """``Since`` and ``Heartbeat`` lines from the supervisor's state file.

    The heartbeat is the supervisor touching state.json every ``heartbeat_s``
    — the one liveness signal that comes from the LOOP rather than the pid, so
    a wedged supervisor (alive, restarting nothing) reads STALE here instead of
    RUNNING. A state file without ``heartbeat_s`` predates the feature: say so
    rather than call an old mtime a wedge.
    """
    from datetime import datetime, timezone

    lines: list[str] = []
    started = state.get("started_at")
    if isinstance(started, str) and started:
        try:
            dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            up = int((datetime.now(timezone.utc) - dt).total_seconds())
            h, m = divmod(max(up, 0) // 60, 60)
            lines.append(f"  Since: {dt.astimezone().strftime('%Y-%m-%d %H:%M')} (up {h}h {m:02d}m)")
        except ValueError:
            pass
    interval = state.get("heartbeat_s")
    last_seen = getattr(daemon, "last_seen_alive", None)
    last = last_seen() if callable(last_seen) else None
    if not interval or not last:
        lines.append("  Heartbeat: none (this daemon predates heartbeat tracking — restart once to enable it)")
        return lines
    try:
        age = int((datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds())
        every = float(interval)
    except (TypeError, ValueError):
        return lines
    if age > 3 * every:
        lines.append(
            f"  Heartbeat: STALE — the loop last ticked {age}s ago (expected every {int(every)}s); "
            "the supervisor may be wedged: navig service restart"
        )
    else:
        lines.append(f"  Heartbeat: {age}s ago (every {int(every)}s)")
    return lines


def status(method: str | None = None) -> tuple[bool, str]:
    """Check NAVIG daemon service status."""
    from navig.daemon.supervisor import NavigDaemon

    if method is not None:
        method = method.strip().lower()

    def _summary_line(detail: str | None) -> str | None:
        if not detail:
            return None
        for raw_line in detail.splitlines():
            line = raw_line.strip()
            if line:
                return " ".join(line.split())
        return None

    daemon_running = NavigDaemon.is_running()
    daemon_pid = NavigDaemon.read_pid()

    lines = []
    lines.append(f"Daemon process: {'RUNNING' if daemon_running else 'STOPPED'}")
    if daemon_pid:
        lines.append(f"  PID: {daemon_pid}")

    if daemon_running and daemon_pid:
        lines.append(_launched_by_line(NavigDaemon, daemon_pid))
    state = NavigDaemon.read_state()
    if state and daemon_running:
        lines.extend(_daemon_vitals(state, NavigDaemon))
        for child in state.get("children", []):
            # Verify the pid NOW; the snapshot's `alive` is what was true when
            # the file was written. Never print ALIVE over a guess.
            live = _child_is_live(child.get("pid"), child.get("create_time"))
            if live is None:
                # Cannot check the pid (typically an elevated daemon seen from a
                # plain shell): say so, and say how — "unverified" alone reads
                # like a problem with the child.
                status_str = (
                    "ALIVE (unverified — run from an elevated shell to check)"
                    if child.get("alive")
                    else "DEAD"
                )
            else:
                status_str = "ALIVE" if live else "DEAD"
            lines.append(
                f"  {child['name']}: {status_str} (pid={child.get('pid', '?')}, restarts={child.get('restart_count', 0)})"
            )

    # Platform-specific service checks
    if sys.platform == "win32":
        nssm_active = False
        if method in (None, "nssm") and has_nssm():
            running_ns, detail_ns = nssm_status()
            nssm_active = bool(running_ns)
            lines.append(f"NSSM service: {'Active' if running_ns else 'Inactive'}")
            summary = _summary_line(detail_ns)
            if summary:
                lines.append(f"  Detail: {summary}")

        if method in (None, "task"):
            running_ts, detail_ts = task_scheduler_status()
            # "Active" used to mean only "the task exists", which is how a task
            # whose last run FAILED and which had no next run still printed
            # green while the daemon was dead. Report what it can actually do.
            health = task_scheduler_health()
            if health.get("installed") is False:
                if method is None and nssm_active:
                    # NSSM is the working backend; `service install` here would
                    # reinstall it or register a redundant second one.
                    lines.append("Task Scheduler: Not installed (NSSM is the active backend)")
                else:
                    lines.append("Task Scheduler: Not installed")
                    lines.append("  Fix: navig service install")
            elif health.get("installed") is None:
                lines.append("Task Scheduler: UNKNOWN (could not read the task)")
                for problem in health.get("problems", []):
                    lines.append(f"  ! {problem}")
            elif health.get("problems"):
                lines.append("Task Scheduler: Installed but NOT healthy")
                for problem in health["problems"]:
                    lines.append(f"  ! {problem}")
                lines.append("  Fix: navig service install   (re-registers with a watchdog trigger)")
            else:
                nxt = health.get("next_run") or "?"
                lines.append(f"Task Scheduler: Healthy (watchdog re-checks, next {nxt})")
                if task_scheduler_restart_task_installed() is False:
                    lines.append(
                        f"  ! restart task '{TASK_RESTART_NAME}' not registered — the deck's "
                        "Restart needs it (an in-tree restart kills itself). Fix: navig service install"
                    )
            summary = _summary_line(detail_ts)
            if summary:
                lines.append(f"  Detail: {summary}")
    else:
        if method in (None, "systemd") and has_systemd():
            running_sd, detail_sd = systemd_status()
            lines.append(f"systemd unit ({SYSTEMD_UNIT}): {'Active' if running_sd else 'Inactive'}")
            summary = _summary_line(detail_sd)
            if summary:
                lines.append(f"  Detail: {summary}")
        if method in (None, "launchd") and has_launchd():
            running_ld, detail_ld = launchd_status()
            lines.append(f"LaunchAgent ({LAUNCHD_LABEL}): {'Running' if running_ld else 'Not running'}")
            lines.append(f"  Detail: {detail_ld}")

    return daemon_running, "\n".join(lines)
