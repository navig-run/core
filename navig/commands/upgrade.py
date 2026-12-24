"""NAVIG upgrade and version command implementations."""
from __future__ import annotations

import sys
from pathlib import Path

from navig import __version__
from navig import console_helper as ch


def run_version(json_output: bool = False) -> None:
    """Show NAVIG version and system info."""
    import json
    import platform
    import random

    from navig.cli._callbacks import _get_hacker_quotes

    if json_output:
        try:
            from navig.update.identity import local_identity

            ident = local_identity()
        except Exception:  # noqa: BLE001 — version output must never fail
            ident = {}
        info = {
            "navig_version": __version__,
            # `version` is what `navig update` reads on a remote node; before it existed the
            # checker saw "unknown" and called every remote host up to date.
            "version": __version__,
            "release": ident.get("release"),
            "commit": ident.get("commit"),
            "layout": ident.get("layout"),
            "python_version": sys.version.split()[0],
            "platform": platform.system(),
            "platform_release": platform.release(),
            "machine": platform.machine(),
        }
        print(json.dumps(info, indent=2))
    else:
        ch.info(f"NAVIG v{__version__}")
        ch.dim(f"Python {sys.version.split()[0]} on {platform.system()} {platform.release()}")
        quote, author = random.choice(_get_hacker_quotes())
        ch.dim(f"💬 {quote} - {author}")


def _find_uv() -> str | None:
    """``uv`` on PATH, else the one the installer keeps beside its venv.

    install.sh / install.ps1 build ``~/.navig/runtime/{uv[.exe], venv/}`` and never put uv
    on PATH, and a uv-built venv has no pip. So on every installer install ``navig
    upgrade`` fell through to ``python -m pip`` and failed with "No module named pip"
    (measured on a clean Ubuntu 24.04 VM, 3.26.0 → 3.27.0).
    """
    import shutil

    found = shutil.which("uv")
    if found:
        return found
    runtime_uv = Path(sys.prefix).parent / ("uv.exe" if sys.platform == "win32" else "uv")
    return str(runtime_uv) if runtime_uv.is_file() else None


def _park_running_launcher() -> Path | None:
    """Move the running ``Scripts\\navig.exe`` aside so the upgrade can write a new one.

    Windows refuses to delete a running executable but allows renaming it. Measured on a
    clean Windows 11 VM: ``navig upgrade`` 3.26.0 → 3.27.0 failed with "failed to remove
    file …/Scripts/navig.exe … being used by another process (os error 32)" — the very
    launcher running the upgrade. No-op elsewhere.
    """
    if sys.platform != "win32":
        return None
    import os

    launcher = Path(sys.prefix) / "Scripts" / "navig.exe"
    if not launcher.is_file():
        return None
    for stale in launcher.parent.glob("navig.exe.old-*"):
        try:
            stale.unlink()  # an earlier upgrade's parked launcher, no longer running
        except OSError:
            pass
    parked = launcher.with_name(f"navig.exe.old-{os.getpid()}")
    try:
        launcher.rename(parked)
    except PermissionError as exc:
        # uv's launcher keeps its own .exe open while it runs (it reads the appended
        # script), so from INSIDE `navig upgrade` neither rename nor delete is allowed —
        # measured: PermissionError 13 on the VM. Only a deferred upgrade can replace it.
        raise _LauncherLocked(str(launcher)) from exc
    except OSError:
        return None
    return parked


class _LauncherLocked(RuntimeError):
    """The running ``navig.exe`` cannot be moved; the upgrade must run after it exits."""


def _defer_windows_upgrade(cmd: list[str]) -> Path | None:
    """Run *cmd* once this navig process chain has exited. Returns the log path, or None.

    A hidden PowerShell waits for every ancestor launched from the venv's ``Scripts``
    (the locked ``navig.exe`` and its venv ``python.exe``) and this process, then runs the
    same uv command, logging to ``upgrade.log`` so the result can be checked afterwards.
    """
    import os
    import subprocess

    from navig.platform import paths
    from navig.platform.process import spawn_kwargs

    pids = [os.getpid()]
    try:
        import psutil

        scripts = str((Path(sys.prefix) / "Scripts").resolve()).lower()
        for parent in psutil.Process().parents():
            try:
                if (parent.exe() or "").lower().startswith(scripts):
                    pids.append(parent.pid)
            except (psutil.Error, OSError):
                continue
    except Exception:  # noqa: BLE001 — without psutil, the direct parent is the launcher chain
        pids.append(os.getppid())

    log = paths.log_dir() / "upgrade.log"

    def _q(value: object) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    script = (
        f"foreach ($i in @({','.join(str(p) for p in pids)})) "
        "{ Wait-Process -Id $i -ErrorAction SilentlyContinue }; "
        f"& {' '.join(_q(c) for c in cmd)} *> {_q(log)}"
    )
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            # A hidden console (CREATE_NO_WINDOW), NOT DETACHED_PROCESS: Windows PowerShell
            # 5.1 started with no console at all never ran the script (measured on the VM).
            # Its own process group keeps a Ctrl+C in this terminal from reaching it.
            **spawn_kwargs(new_group=True),
        )
    except OSError:
        return None
    return log


def _restore_launcher(parked: Path | None) -> None:
    """Put the parked launcher back when the upgrade did not write a new one."""
    if parked is None:
        return
    launcher = parked.with_name("navig.exe")
    if not launcher.exists():
        try:
            parked.rename(launcher)
        except OSError:
            pass


def _has_pip() -> bool:
    import importlib.util

    return importlib.util.find_spec("pip") is not None


def run_upgrade(check: bool = False, force: bool = False) -> None:
    """Upgrade NAVIG to the latest version."""
    import shutil
    import subprocess

    from rich.console import Console as _RC

    _con = _RC()
    src_dir = Path(__file__).resolve().parent.parent.parent  # navig/commands/upgrade.py → navig-core/
    # NOT `(src_dir/".git").exists()`: `.git` is at the monorepo ROOT, not inside `core/`, so
    # that was False on an editable install → `navig upgrade` took the pip path and never
    # pulled (the #533 trap). Ask git whether it actually tracks navig's source here.
    from navig.commands.update import _is_navig_git_checkout

    is_git = _is_navig_git_checkout(src_dir)

    # One engine behind every verb: on a slot runtime (the outpost brain) an upgrade is a
    # staged, health-gated release with automatic rollback — never an in-place pip install
    # into the venv the daemon is running from.
    if not check and not is_git:
        try:
            from navig.config import get_config_manager
            from navig.update.lifecycle import UpdateEngine
            from navig.update.sources import engine_inputs

            source, _channel, cfg = engine_inputs(get_config_manager(), None)
            slotted = UpdateEngine([], source=source, remote_ops=object(), config=cfg)._slot_manager()
        except Exception:  # noqa: BLE001 — detection failing must not block the classic path
            slotted = None
        if slotted is not None:
            _con.print("[cyan]▶[/cyan] Release-slot runtime — delegating to [bold]navig update run[/bold]")
            from navig.commands.update import update_run

            update_run(host=None, group=None, all_hosts=False, channel=None, force=force,
                       dry_run=False, no_rollback=False, no_restart=False, skip_backup=False,
                       drop=[], allow_dropping_patches=False, upgrade_deps=False, no_detach=False, result_file=None,
                       json_out=False)
            return

    # ------------------------------------------------------------------ check
    if check:
        if is_git:
            try:
                log = subprocess.run(
                    ["git", "-C", str(src_dir), "log", "--oneline", "-1"],
                    capture_output=True,
                    text=True,
                    timeout=5, encoding="utf-8", errors="replace",
                )
                commit = log.stdout.strip()
                _con.print(f"[green]✓[/green] NAVIG v{__version__}  [dim]{commit}[/dim]")
                _con.print("[dim]Run [bold]navig upgrade[/bold] to pull latest commits.[/dim]")
            except Exception as exc:
                _con.print(f"[dim]Could not read git info: {exc}[/dim]")
        else:
            # Ask the update source for real — this used to print the local version only.
            latest, err = None, None
            try:
                from navig.config import get_config_manager
                from navig.update.sources import engine_inputs

                source, _ch, _cfg = engine_inputs(get_config_manager(), None)
                latest = source.latest_version()
            except Exception as exc:  # noqa: BLE001 — report it, never pretend to be current
                err = str(exc)[:160]
            if err:
                _con.print(f"[yellow]⚠[/yellow] NAVIG v{__version__} — could not check for updates: {err}")
                raise SystemExit(1)
            from navig.update.models import _version_lt

            if latest and _version_lt(__version__, latest):
                _con.print(f"[yellow]▲[/yellow] NAVIG v{__version__} → [bold cyan]v{latest}[/bold cyan] available")
                _con.print("[dim]Run [bold]navig upgrade[/bold] (or navig update run) to apply it.[/dim]")
            else:
                _con.print(f"[green]✓[/green] NAVIG v{__version__} is the latest ({source.label})")
        return

    # ---------------------------------------------------------------- upgrade
    old_version = __version__
    success = False

    if is_git:
        _con.print(f"[cyan]▶[/cyan] Pulling latest from git… [dim]({src_dir})[/dim]")
        _git_env = {**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0"}
        try:
            pull = subprocess.run(
                [
                    "git",
                    "-C",
                    str(src_dir),
                    "-c",
                    "http.connectTimeout=10",
                    "-c",
                    "http.lowSpeedLimit=0",
                    "-c",
                    "http.lowSpeedTime=20",
                    "pull",
                    "--ff-only",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=_git_env, encoding="utf-8", errors="replace",
            )
            if pull.returncode != 0:
                err = pull.stderr.strip()
                _con.print(f"[red]✗[/red] git pull failed:\n[dim]{err[:300]}[/dim]")
                raise SystemExit(1)
            if "Already up to date" in pull.stdout and not force:
                _con.print(f"[green]✓[/green] Already up-to-date (v{old_version})")
                return
            _con.print(f"[dim]{pull.stdout.strip()}[/dim]")
        except FileNotFoundError as _exc:
            _con.print("[red]✗[/red] git not found — install git and retry")
            raise SystemExit(1) from _exc
        except subprocess.TimeoutExpired:
            _con.print(
                "[yellow]⚠[/yellow] git pull timed out (slow network) — reinstalling from local source"
            )

        _con.print("[cyan]▶[/cyan] Reinstalling package…")
        uv = _find_uv()
        if uv:
            cmd = [uv, "pip", "install", "--python", sys.executable, "-e", str(src_dir), "-q"]
        else:
            cmd = [sys.executable, "-m", "pip", "install", "-e", str(src_dir), "-q"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            _con.print(
                f"[yellow]⚠[/yellow] Reinstall warning:\n[dim]{r.stderr.strip()[:300]}[/dim]"
            )
        success = True

    else:
        uv = _find_uv()
        if uv:
            _con.print("[cyan]▶[/cyan] Upgrading via [bold]uv[/bold]…")
            cmd = [uv, "pip", "install", "--python", sys.executable, "--upgrade", "navig"]
            if force:
                cmd.append("--reinstall")
        elif not _has_pip():
            # Neither tool: say how to upgrade instead of a pip traceback.
            _con.print(
                "[red]✗[/red] This environment has neither uv nor pip to upgrade with.\n"
                "  Re-run the installer — it upgrades in place and keeps your settings:\n"
                + (
                    "  [bold]iwr -useb https://navig.run/install.ps1 | iex[/bold]"
                    if sys.platform == "win32"
                    else "  [bold]curl -fsSL https://navig.run/install.sh | bash[/bold]"
                )
            )
            raise SystemExit(1)
        else:
            _con.print("[cyan]▶[/cyan] Upgrading via [bold]pip[/bold]…")
            cmd = [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--upgrade",
                "navig",
                "--disable-pip-version-check",
                "-q",
            ]
            if force:
                cmd.append("--force-reinstall")

        try:
            parked = _park_running_launcher()
        except _LauncherLocked:
            log = _defer_windows_upgrade(cmd)
            if log is None:
                _con.print(
                    "[red]✗[/red] Windows keeps the running navig.exe locked, and the upgrade "
                    "could not be scheduled.\n  Re-run the installer instead: "
                    "[bold]iwr -useb https://navig.run/install.ps1 | iex[/bold]"
                )
                raise SystemExit(1) from None
            _con.print(
                "[cyan]▶[/cyan] Windows keeps the running navig.exe locked, so the upgrade "
                "finishes as soon as this command exits.\n"
                f"  Check in a few seconds: [bold]navig --version[/bold]  [dim](log: {log})[/dim]"
            )
            return
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                _restore_launcher(parked)
                _con.print(f"[red]✗[/red] Upgrade failed:\n[dim]{r.stderr.strip()[:400]}[/dim]")
                raise SystemExit(1)
            _restore_launcher(parked)  # no-op when the upgrade wrote a new launcher
            success = True
        except subprocess.TimeoutExpired as _exc:
            _restore_launcher(parked)
            _con.print("[red]✗[/red] Upgrade timed out — check your network connection")
            raise SystemExit(1) from _exc

    if success:
        try:
            import importlib

            import navig as _nav

            importlib.reload(_nav)
            new_version = _nav.__version__
        except Exception:
            new_version = "?"
        if new_version != old_version:
            _con.print(
                f"[bold green]✓[/bold green] Upgraded [cyan]v{old_version}[/cyan] → [bold cyan]v{new_version}[/bold cyan]"
            )
        else:
            _con.print(f"[bold green]✓[/bold green] NAVIG v{new_version} is ready")

        try:
            _venv_exe = (
                Path(__file__).resolve().parent.parent.parent
                / ".venv"
                / "Scripts"
                / "navig.exe"
            )
            _path_navig = shutil.which("navig")
            _path_exe = Path(_path_navig) if _path_navig else None
            if _venv_exe.exists() and _path_exe and _path_exe.exists() and _venv_exe != _path_exe:
                shutil.copy2(str(_venv_exe), str(_path_exe))
                _con.print(f"[dim]↳ PATH entry point updated: {_path_exe}[/dim]")
        except Exception:
            pass  # Never fail the upgrade over a PATH sync issue
