from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import typer

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.rule import Rule
    from rich.status import Status
    from rich.table import Table

    _RICH = True
except ImportError:
    _RICH = False


def _con():
    return Console(highlight=False) if _RICH else None


def _p(con, msg):
    import re

    if _RICH and con:
        con.print(msg)
    else:
        print(re.sub(r"\[/?[^\]]*\]", "", msg))


@dataclass
class _Result:
    label: str
    ok: bool = True
    note: str = ""
    elapsed: float = 0.0
    warnings: list[str] = field(default_factory=list)
    changed: bool = False  # True when this step actually applied new code (drives the daemon reload)


def _find_uv() -> str | None:
    """Locate uv, preferring NAVIG's bundled runtime copy.

    The installer keeps uv self-contained at ``~/.navig/runtime/uv`` and off
    PATH, so ``shutil.which`` alone would miss it and fall back to ``pip`` —
    which the uv-built venv has no pip for. We derive the runtime root from
    ``sys.executable`` (``<runtime>/venv/(Scripts|bin)/python``) and only then
    fall back to any uv on PATH (e.g. for dev installs).
    """
    exe = "uv.exe" if os.name == "nt" else "uv"
    candidates = []
    try:
        candidates.append(Path(sys.executable).resolve().parents[2] / exe)
    except Exception:  # noqa: BLE001
        pass  # sys.executable shape unexpected; fall through to other lookups
    candidates.append(Path.home() / ".navig" / "runtime" / exe)
    for c in candidates:
        try:
            if c.exists():
                return str(c)
        except Exception:  # noqa: BLE001
            pass  # unreadable path; try the next candidate
    return shutil.which("uv")


def _git_head(src_dir) -> str:
    """Current HEAD sha of *src_dir*, or "" when it can't be read."""
    try:
        r = subprocess.run(
            ["git", "-C", str(src_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5, encoding="utf-8", errors="replace",
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _git_commits_behind(src_dir) -> int | None:
    """Commits *src_dir*'s HEAD is behind its upstream after a fetch, or None if unknown.

    The version string only bumps on a release tag, so an editable checkout at the released
    version with newer upstream commits compares "up to date" — this is the git-truthful
    signal ``navig update`` plans a git install from.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        fetch = subprocess.run(
            [
                "git",
                "-C",
                str(src_dir),
                "-c",
                "http.connectTimeout=10",
                "-c",
                "http.lowSpeedTime=20",
                "fetch",
                "--quiet",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=env, encoding="utf-8", errors="replace",
        )
        if fetch.returncode != 0:
            return None
        r = subprocess.run(
            ["git", "-C", str(src_dir), "rev-list", "--count", "HEAD..@{u}"],
            capture_output=True,
            text=True,
            timeout=5, encoding="utf-8", errors="replace",
        )
        if r.returncode != 0:
            return None
        return int((r.stdout or "").strip() or 0)
    except Exception:  # noqa: BLE001
        return None


def _is_navig_git_checkout(src_dir) -> bool:
    """True when *src_dir* is a NAVIG source checkout under git that we can ``git pull``.

    NOT ``(src_dir / ".git").exists()``: in this monorepo ``.git`` lives at the repo ROOT,
    not inside the editable ``core/`` src dir — so that check is False on the operator's own
    editable install, and ``navig update`` silently took the pip path and NEVER pulled. And
    NOT a bare ``git rev-parse``: that would false-positive on a wheel installed into a venv
    that merely sits inside some unrelated git repo. Instead confirm git actually TRACKS
    navig's own source at this path (``ls-files --error-unmatch``), which is true for an
    editable checkout and false for a wheel in site-packages.
    """
    try:
        r = subprocess.run(
            ["git", "-C", str(src_dir), "ls-files", "--error-unmatch", "navig/__init__.py"],
            capture_output=True,
            text=True,
            timeout=5, encoding="utf-8", errors="replace",
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _step_git(src_dir, force):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    t0 = time.monotonic()
    before = _git_head(src_dir)
    try:
        pull = subprocess.run(
            [
                "git",
                "-C",
                str(src_dir),
                "-c",
                "http.connectTimeout=10",
                "-c",
                "http.lowSpeedTime=20",
                "pull",
                "--ff-only",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=env, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return _Result(
            "Sync with upstream",
            ok=False,
            note="git not found",
            elapsed=time.monotonic() - t0,
        )
    except subprocess.TimeoutExpired:
        return _Result(
            "Sync with upstream",
            ok=False,
            note="git pull timed out",
            elapsed=time.monotonic() - t0,
        )
    elapsed = time.monotonic() - t0
    if pull.returncode != 0:
        return _Result(
            "Sync with upstream",
            ok=False,
            note=pull.stderr.strip()[:120],
            elapsed=elapsed,
        )
    after = _git_head(src_dir)
    moved = bool(before and after and before != after)
    # HEAD delta — NOT __version__ — is the truthful "did anything change" signal on a
    # git checkout: the version string only bumps on a release tag, so a pull of N real
    # feature commits leaves it identical and the old code reported "up to date". Count
    # the commits so the summary says "+N commits" instead of lying.
    n_commits = 0
    if moved:
        try:
            rc = subprocess.run(
                ["git", "-C", str(src_dir), "rev-list", "--count", f"{before}..{after}"],
                capture_output=True,
                text=True,
                timeout=5, encoding="utf-8", errors="replace",
            )
            n_commits = int((rc.stdout or "").strip() or 0) if rc.returncode == 0 else 0
        except Exception:  # noqa: BLE001
            n_commits = 0
    if not moved and not force:
        return _Result(
            "Sync with upstream",
            ok=True,
            note="already on latest commit",
            elapsed=elapsed,
        )
    if moved:
        note = f"+{n_commits} commit{'s' if n_commits != 1 else ''} → {after[:8]}"
    else:
        note = (pull.stdout.strip().splitlines()[-1] if pull.stdout.strip() else "")[:80]
    result = _Result(
        "Sync with upstream", ok=True, note=note, elapsed=elapsed, changed=moved or force
    )
    t1 = time.monotonic()
    uv = _find_uv()
    if uv:
        cmd = [
            uv,
            "pip",
            "install",
            "--python",
            sys.executable,
            "-e",
            str(src_dir),
            "-q",
        ]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "-e", str(src_dir), "-q"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    result.elapsed += time.monotonic() - t1
    if r.returncode != 0:
        result.ok = False
        result.note = r.stderr.strip()[:120]
    return result


def _step_pypi(force):
    t0 = time.monotonic()
    uv = _find_uv()
    if uv:
        cmd = [uv, "pip", "install", "--python", sys.executable, "--upgrade", "navig"]
        if force:
            cmd.append("--reinstall")
    else:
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
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        elapsed = time.monotonic() - t0
        return _Result(
            "Update via package manager",
            ok=r.returncode == 0,
            note="" if r.returncode == 0 else r.stderr.strip()[:120],
            elapsed=elapsed,
        )
    except subprocess.TimeoutExpired:
        return _Result(
            "Update via package manager",
            ok=False,
            note="timed out",
            elapsed=time.monotonic() - t0,
        )


def _step_doctor(skip_sections: frozenset[str] | set[str] = frozenset()):
    t0 = time.monotonic()
    warnings = []
    try:
        # collect_report is the canonical programmatic doctor seam — the exact
        # checks `navig doctor --json` runs, INCLUDING the Python Deps import
        # probe: a package refresh that exits 0 can still leave a runtime import
        # (yaml, rich, pydantic, cryptography) broken, and skipping that section
        # reported such an install as "no issues". The probe is in-process imports
        # only — no pip, no network. Any non-ok row (⚠ warn or ✗ fail) is surfaced.
        # skip_sections lets the caller drop rows that are transiently misleading
        # mid-update (e.g. "Daemon" freshness right before the reload step).
        from navig.commands.doctor import collect_report

        report = collect_report(quiet=True, skip_deps=False)
        for section in report.get("sections", []):
            if section.get("name") in skip_sections:
                continue
            for check in section.get("checks", []):
                if not check.get("ok", True):
                    label = str(check.get("label", "")).strip()
                    detail = str(check.get("detail", "")).strip()
                    warnings.append(f"{label}: {detail}" if detail else (label or "issue"))
    except Exception:  # noqa: BLE001
        pass  # best-effort; failure is non-critical
    note = f"{len(warnings)} warning(s)" if warnings else "no issues"
    return _Result(
        "Config doctor",
        ok=True,
        note=note,
        elapsed=time.monotonic() - t0,
        warnings=warnings,
    )


def _step_plugins():
    """List installed user plugins — this step does NOT upgrade any of them.

    `_step_pypi` above runs `pip/uv install --upgrade navig` for the CORE package
    only, and nothing in this command upgrades a plugin. The note used to read
    "N user plugin(s)" under a step called "Plugins", in a command whose other steps
    really do update things — close enough to a claim that they had been.

    Actually upgrading them here is not a safe swap: first-party plugins in a dev
    install are EDITABLE local checkouts, and a blanket `--upgrade` would replace an
    operator's working copy with whatever PyPI has. Detecting editable vs published
    (`direct_url.json` → `dir_info.editable`) before choosing a source is its own
    piece of work, so the note says what happened instead of implying more.

    The failure path changed too: an exception returned `ok=True, "up to date"`,
    i.e. it could not list plugins and reported the strongest possible success. It
    now reports failure with the reason. This does not change `navig update`'s exit
    code — only `r1` (git/pypi) is checked for that — only the icon this step draws.
    """
    t0 = time.monotonic()
    try:
        from navig.plugins import get_plugin_manager

        mgr = get_plugin_manager()
        user_plugins = [
            p for p in (mgr.list_plugins() or {}).values() if getattr(p, "source", "") == "user"
        ]
        note = (
            f"{len(user_plugins)} installed — not upgraded by this step"
            if user_plugins
            else "no user plugins"
        )
        return _Result("Plugins", ok=True, note=note, elapsed=time.monotonic() - t0)
    except Exception as exc:  # noqa: BLE001 — a listing failure is not "up to date"
        return _Result(
            "Plugins",
            ok=False,
            note=f"could not list plugins: {type(exc).__name__}",
            elapsed=time.monotonic() - t0,
        )


def _reload_version():
    try:
        import importlib

        import navig as _nav

        importlib.reload(_nav)
        return _nav.__version__
    except Exception:
        return "?"


def _step_reload_daemon(interactive: bool):
    """Reload the running daemon so freshly-installed code goes LIVE.

    An editable/pip install loads its source into memory once at boot, so a pull or
    upgrade only changes files on disk — the running daemon (the Telegram bot, gateway
    and scheduler) keeps executing the OLD code until the process restarts. This is the
    #1 "merged but not live" gap: ``update`` said ✓ while the bot ran stale code. This
    step closes it by restarting the daemon after a successful, change-applying update.

    Elevation-aware: a daemon at High integrity (Administrator) can't be stopped from a
    normal terminal ("Access denied"). When interactive we relaunch
    ``navig service restart --admin`` (one UAC prompt); when NOT interactive we refuse
    to pop a blocking UAC dialog and instead report the exact command — so an unattended
    ``navig update`` never hangs on a prompt.
    """
    import subprocess

    t0 = time.monotonic()
    try:
        from navig.daemon.supervisor import NavigDaemon
    except Exception:  # noqa: BLE001
        return _Result(
            "Reload daemon (live code)",
            ok=True,
            note="daemon module unavailable — skipped",
            elapsed=time.monotonic() - t0,
        )

    try:
        running = NavigDaemon.is_running()
    except Exception:  # noqa: BLE001
        running = False
    if not running:
        return _Result(
            "Reload daemon (live code)",
            ok=True,
            note="daemon not running — nothing to reload",
            elapsed=time.monotonic() - t0,
        )

    pid = None
    try:
        pid = NavigDaemon.read_pid()
    except Exception:  # noqa: BLE001
        pass

    need_admin = False
    try:
        from navig.commands.service import _is_elevated, _process_is_elevated

        need_admin = bool(_process_is_elevated(pid)) and not _is_elevated()
    except Exception:  # noqa: BLE001
        need_admin = False

    if need_admin and not interactive:
        return _Result(
            "Reload daemon (live code)",
            ok=False,
            note="daemon runs elevated — run:  navig service restart --admin",
            elapsed=time.monotonic() - t0,
        )

    cmd = [sys.executable, "-m", "navig", "service", "restart"]
    if need_admin:
        cmd.append("--admin")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return _Result(
            "Reload daemon (live code)",
            ok=False,
            note="restart timed out",
            elapsed=time.monotonic() - t0,
        )
    if r.returncode == 0:
        new_pid = None
        try:
            new_pid = NavigDaemon.read_pid()
        except Exception:  # noqa: BLE001
            pass
        note = f"restarted (pid {new_pid})" if new_pid else "restarted — new code live"
        return _Result(
            "Reload daemon (live code)", ok=True, note=note, elapsed=time.monotonic() - t0
        )
    err = (r.stderr.strip() or r.stdout.strip() or "restart failed")[:120]
    return _Result(
        "Reload daemon (live code)", ok=False, note=err, elapsed=time.monotonic() - t0
    )


def _sync_path(src_dir, con):
    try:
        venv_exe = src_dir / ".venv" / "Scripts" / "navig.exe"
        path_navig = shutil.which("navig")
        path_exe = Path(path_navig) if path_navig else None
        if venv_exe.exists() and path_exe and path_exe.exists() and venv_exe != path_exe:
            shutil.copy2(str(venv_exe), str(path_exe))
            _p(con, f"[dim]  + PATH entry synced: {path_exe}[/dim]")
    except Exception:  # noqa: BLE001
        pass  # best-effort; failure is non-critical


def _offer_redeploys(con):
    """After a successful local update, offer to refresh the deployed Lighthouse
    edge + deck when they're behind what this (now-updated) navig ships.

    This is the "automatic, user-friendly" half: the user runs ``navig update``
    and is prompted to push the matching edge/deck — nothing to remember.

    Both prompts default to YES and publish to the user's public edge, so they are only
    for a person at a terminal: a detached or piped update never asks.
    """
    try:
        if not sys.stdin.isatty():
            return
    except (AttributeError, ValueError):
        return
    try:
        from navig.core import Config

        cfg = Config()
    except Exception:  # noqa: BLE001
        return
    import navig as _nav

    cur = str(getattr(_nav, "__version__", "") or "")

    # Lighthouse edge — bundled worker version vs the live one.
    try:
        from navig.commands.lighthouse import (
            _bundled_worker_version,
            _deployed_worker_version,
        )

        url = str(cfg.get("cloud.lighthouse_url", "") or "").strip()
        if url:
            latest = _bundled_worker_version()
            deployed = _deployed_worker_version(url)
            if latest and deployed and latest != deployed:
                _p(con, f"[yellow]  Lighthouse edge behind:[/yellow] deployed v{deployed} · bundled v{latest}")
                if typer.confirm("  Redeploy Lighthouse now?", default=True):
                    subprocess.run(
                        [sys.executable, "-m", "navig", "lighthouse", "redeploy"], check=False
                    )
    except Exception:  # noqa: BLE001
        pass  # best-effort; never fail an update on the redeploy nudge

    # Deck — navig version it was deployed from vs this one.
    try:
        url = str(cfg.get("deck.public_url", "") or "").strip()
        deployed = str(cfg.get("deck.deployed_version", "") or "").strip()
        if url and deployed and deployed != cur:
            _p(con, f"[yellow]  Deck behind:[/yellow] deployed v{deployed} · this navig v{cur}")
            if typer.confirm("  Redeploy the deck now?", default=True):
                subprocess.run([sys.executable, "-m", "navig", "miniapp", "deploy"], check=False)
    except Exception:  # noqa: BLE001
        pass


def _run_update(check=False, force=False, dry_run=False, channel=None, restart=True):
    con = _con()
    t_total = time.monotonic()
    from navig import __version__

    old_version = __version__
    src_dir = Path(__file__).resolve().parent.parent.parent
    is_git = _is_navig_git_checkout(src_dir)
    install_type = "git" if is_git else "pip"

    if check:
        if _RICH and con:
            grid = Table.grid(padding=(0, 2))
            grid.add_column(style="dim")
            grid.add_column(style="cyan bold")
            grid.add_row("Version", old_version)
            grid.add_row("Install", install_type)
            grid.add_row("Source", str(src_dir))
            if is_git:
                try:
                    log = subprocess.run(
                        ["git", "-C", str(src_dir), "log", "--oneline", "-1"],
                        capture_output=True,
                        text=True,
                        timeout=5, encoding="utf-8", errors="replace",
                    )
                    grid.add_row("Commit", log.stdout.strip()[:72])
                except Exception:  # noqa: BLE001
                    pass  # best-effort; failure is non-critical
            con.print(
                Panel(
                    grid,
                    title="[bold]NAVIG[/bold]",
                    border_style="cyan",
                    padding=(0, 2),
                )
            )
            con.print("[dim]  Run [bold]navig update[/bold] to apply updates.[/dim]")
        else:
            print(f"NAVIG  v{old_version}  ({install_type})  {src_dir}")
        return

    if dry_run:
        _p(
            con,
            f"[dim]DRY RUN:[/dim]  Would upgrade NAVIG v[cyan]{old_version}[/cyan] ({install_type})",
        )
        return

    if _RICH and con:
        con.print()
        con.print(
            Rule(
                title=f"  [bold]NAVIG[/bold]  [dim]v{old_version}[/dim]  [dim]·[/dim]  [dim]{install_type}[/dim]  ",
                style="dim",
            )
        )
        con.print()
    else:
        print(f"\n-- NAVIG update  v{old_version}  ({install_type}) --\n")

    results = []

    def _run_step(label, fn):
        if _RICH and con:
            with Status(f"  [dim]{label}...[/dim]", console=con, spinner="dots"):
                r = fn()
        else:
            print(f"  ... {label}", flush=True)
            r = fn()
        results.append(r)
        if _RICH and con:
            icon = "[bold green]\u2713[/bold green]" if r.ok else "[bold red]\u2717[/bold red]"
            note_style = "dim" if r.ok else "yellow"
            note_part = (
                f"  [dim]\u00b7[/dim]  [{note_style}]{r.note[:52]}[/{note_style}]" if r.note else ""
            )
            con.print(f"  {icon}  {label}{note_part}  [dim]{r.elapsed:.1f}s[/dim]")
        else:
            status = "OK" if r.ok else "FAIL"
            note = f"  | {r.note}" if r.note else ""
            print(f"  {status}  {label}{note}  ({r.elapsed:.1f}s)")
        return r

    if is_git:
        r1 = _run_step("Sync with upstream", lambda: _step_git(src_dir, force))
    else:
        r1 = _run_step("Update via package manager", lambda: _step_pypi(force))

    if not r1.ok:
        _p(con, "\n[red]Update failed — see note above.[/red]")
        raise SystemExit(1)

    new_version = _reload_version()
    # Did we actually apply new code? On a git checkout the version string is unreliable
    # (it only bumps on a release tag), so trust the pull's HEAD delta; on a pip install
    # the version change IS the signal.
    applied = bool(r1.changed) if is_git else (new_version != old_version)
    will_reload = restart and applied

    # Skip the "Daemon" freshness row in the doctor summary when we're ABOUT to reload:
    # post-pull the running daemon is transiently "stale" (disk moved ahead of it) until the
    # reload step below restarts it, so printing "STALE — Restart to load: navig update"
    # DURING a navig update is self-contradictory. Under --no-restart (will_reload False) we
    # KEEP it — a daemon deliberately left on the old code IS worth flagging.
    _run_step(
        "Config doctor",
        lambda: _step_doctor(skip_sections={"Daemon"} if will_reload else frozenset()),
    )
    _run_step("Plugins", _step_plugins)

    # Make the new code LIVE: restart the running daemon. Without this, 'update' refreshes
    # disk but the running bot keeps executing the code it loaded at boot — the exact gap
    # this change closes. Only when something changed and the user didn't pass --no-restart.
    if will_reload:
        r_reload = _run_step(
            "Reload daemon (live code)",
            lambda: _step_reload_daemon(sys.stdin.isatty()),
        )
        if not r_reload.ok:
            _p(
                con,
                "[yellow]  Code is updated on disk, but the live daemon was NOT reloaded — "
                "it still runs the old code.[/yellow]",
            )

    total_elapsed = time.monotonic() - t_total

    if _RICH and con:
        con.print()
        if applied and is_git:
            title = (
                f"  [bold green]✓[/bold green]  [bold cyan]{r1.note}[/bold cyan]  "
                f"[dim]·  {total_elapsed:.1f}s[/dim]  "
            )
        elif applied:
            title = (
                f"  [bold green]\u2713[/bold green]  [dim]{old_version}[/dim]  [dim]→[/dim]  "
                f"[bold cyan]{new_version}[/bold cyan]  [dim]·  {total_elapsed:.1f}s[/dim]  "
            )
        else:
            title = (
                f"  [bold green]\u2713[/bold green]  [bold cyan]{new_version}[/bold cyan]  "
                f"[dim]up to date  ·  {total_elapsed:.1f}s[/dim]  "
            )
        con.print(Rule(title=title, style="green"))
        con.print()
    else:
        if applied and is_git:
            arrow = r1.note
        elif applied:
            arrow = f"{old_version} -> {new_version}"
        else:
            arrow = f"{new_version} up to date"
        print(f"\nOK  {arrow}  ({total_elapsed:.1f}s)\n")

    all_warnings = [w for r in results for w in r.warnings]
    if all_warnings and _RICH and con:
        lines = "\n".join(f"  [yellow]-[/yellow] {w}" for w in all_warnings)
        con.print(
            Panel(
                lines,
                title="[bold yellow]Warnings[/bold yellow]",
                border_style="yellow",
                padding=(0, 2),
            )
        )
        con.print()

    _sync_path(src_dir, con)

    # After a successful local update, offer to refresh the deployed edge + deck.
    _offer_redeploys(con)


def _engine_inputs(cm, channel: str | None):
    """``(source, channel, update_config)`` — see :func:`navig.update.sources.engine_inputs`."""
    from navig.update.sources import engine_inputs

    return engine_inputs(cm, channel)


# ============================================================================
# Typer sub-application  (navig update <subcommand>)
# ============================================================================

update_app = typer.Typer(
    name="update",
    help="Upgrade NAVIG across local and remote nodes.",
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)


@update_app.callback(invoke_without_command=True)
def _update_callback(
    ctx: typer.Context,
    check: bool = typer.Option(
        False,
        "--check",
        "-c",
        help="[legacy] Check version only — alias for 'navig update check'.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="[legacy] Force update — alias for 'navig update run --force'.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="[legacy] Dry-run — alias for 'navig update run --dry-run'.",
    ),
    no_restart: bool = typer.Option(
        False,
        "--no-restart",
        help="Don't reload the running daemon after updating (leave the live bot on the old code).",
    ),
    channel: str | None = typer.Option(None, "--channel", hidden=True),
) -> None:
    """Upgrade NAVIG.

    Run ``navig update --help`` for all sub-commands or use the legacy
    flags ``--check`` / ``--force`` / ``--dry-run`` for backward compat.

    After a successful update the running daemon is restarted so the new code goes
    live immediately — pass ``--no-restart`` to skip that.
    """
    if ctx.invoked_subcommand is not None:
        return

    # Legacy backward-compat shim
    if check or (not force and not dry_run):
        _run_update(
            check=check or (not force and not dry_run),
            force=force,
            dry_run=dry_run,
            channel=channel,
            restart=not no_restart,
        )
        return

    _run_update(
        check=check, force=force, dry_run=dry_run, channel=channel, restart=not no_restart
    )


# ---------------------------------------------------------------------------
# navig update check
# ---------------------------------------------------------------------------


@update_app.command("check")
def update_check(
    host: str | None = typer.Option(None, "--host", "-H", help="Target host (default: local)."),
    group: str | None = typer.Option(None, "--group", "-g", help="Host group name."),
    all_hosts: bool = typer.Option(False, "--all", "-a", help="Check all configured hosts."),
    channel: str | None = typer.Option(
        None, "--channel", help="stable · beta · nightly · wheelhouse (default: update.channel)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Check current vs. latest available version (no changes made)."""
    from navig.config import get_config_manager
    from navig.update.lifecycle import UpdateEngine
    from navig.update.targets import TargetResolver

    cm = get_config_manager()
    try:
        source, channel, upd_cfg = _engine_inputs(cm, channel)
    except Exception as exc:
        typer.echo(f"Error building source: {exc}", err=True)
        raise typer.Exit(1) from exc

    try:
        targets = TargetResolver(cm).resolve(host=host, group=group, all_hosts=all_hosts)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    engine = UpdateEngine(targets=targets, source=source, config=upd_cfg)
    plan = engine.plan(force=False)

    if json_out:
        import json as _json

        out = [vi.to_dict() for vi in plan.version_infos.values()]
        typer.echo(_json.dumps(out, indent=2))
        if any(vi.error for vi in plan.version_infos.values()):
            raise typer.Exit(1)
        return

    con = _con()
    for vi in plan.version_infos.values():
        if vi.needs_update:
            build = ""
            if vi.latest_release:
                build = f"  [dim]{(vi.current_commit or vi.current_release or '?')[:9]} → {(vi.latest_commit or vi.latest_release)[:9]}[/dim]"
            _p(
                con,
                f"[yellow][!][/yellow]  [bold]{vi.node_id}[/bold]  "
                f"[dim]{vi.current}[/dim] → [cyan bold]{vi.latest}[/cyan bold]{build}  "
                f"[dim]({vi.source_name})[/dim]",
            )
        elif vi.error:
            _p(
                con,
                f"[red][✗][/red]  [bold]{vi.node_id}[/bold]  [red]{vi.error}[/red]",
            )
        else:
            _p(
                con,
                f"[green][✓][/green]  [bold]{vi.node_id}[/bold]  "
                f"[cyan]{vi.current}[/cyan]  [dim]up to date[/dim]",
            )
    if any(vi.error for vi in plan.version_infos.values()):
        raise typer.Exit(1)
    if any(vi.needs_update for vi in plan.version_infos.values()):
        _p(con, "[dim]Next step: navig update run[/dim]")


# ---------------------------------------------------------------------------
# navig update run
# ---------------------------------------------------------------------------


@update_app.command("run")
def update_run(
    host: str | None = typer.Option(None, "--host", "-H", help="Target host (default: local)."),
    group: str | None = typer.Option(None, "--group", "-g", help="Host group."),
    all_hosts: bool = typer.Option(False, "--all", "-a", help="Update all configured hosts."),
    channel: str | None = typer.Option(
        None, "--channel", help="stable · beta · nightly · wheelhouse (default: update.channel)."
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Update even if already on latest."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show plan without applying."),
    no_rollback: bool = typer.Option(
        False, "--no-rollback", help="Disable auto-rollback on failure."
    ),
    no_restart: bool = typer.Option(
        False,
        "--no-restart",
        help="Don't reload the local daemon after updating (leave the live bot on the old code).",
    ),
    skip_backup: bool = typer.Option(
        False, "--skip-backup", help="In-place installs: skip the pre-update snapshot used for rollback."
    ),
    drop: list[str] = typer.Option(
        [], "--drop", help="Slot installs: leave this installed dist out of the new release (repeatable)."
    ),
    allow_dropping_patches: bool = typer.Option(
        False,
        "--allow-dropping-patches",
        help="Slot installs: proceed even though files patched in place in the live release will not carry over.",
    ),
    upgrade_deps: bool = typer.Option(
        False,
        "--upgrade-deps",
        help="Slot installs: also take the newest third-party packages (default: keep the live versions).",
    ),
    no_detach: bool = typer.Option(False, "--no-detach", hidden=True),
    result_file: str | None = typer.Option(None, "--result-file", hidden=True),
    json_out: bool = typer.Option(False, "--json", help="Output JSON result."),
) -> None:
    """Apply updates to one or more nodes.

    On a systemd-supervised runtime (the outpost brain) the update is a **release slot**:
    the whole release — core plus every installed plugin — is built into a fresh venv,
    smoke-tested, swapped in atomically, and kept only if the daemon comes back healthy on
    it; otherwise the previous release is restored automatically. It runs as its own
    transient systemd unit, so a dropped SSH session cannot interrupt it.

    Elsewhere the install is in place, verified against the expected version, and rolled
    back to a pre-update snapshot on failure. The running daemon is restarted afterwards —
    pass ``--no-restart`` to skip that.
    """
    from navig.config import get_config_manager
    from navig.update.lifecycle import UpdateEngine
    from navig.update.targets import TargetResolver

    cm = get_config_manager()
    try:
        source, channel, upd_cfg = _engine_inputs(cm, channel)
    except Exception as exc:
        typer.echo(f"Error building source: {exc}", err=True)
        raise typer.Exit(1) from exc

    try:
        targets = TargetResolver(cm).resolve(host=host, group=group, all_hosts=all_hosts)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    upd_cfg = dict(upd_cfg)
    if drop:
        upd_cfg["drop"] = list(upd_cfg.get("drop") or []) + list(drop)
    if allow_dropping_patches:
        upd_cfg["allow_dropping_patches"] = True
    if upgrade_deps:
        upd_cfg["_upgrade_deps"] = True

    local_only = not host and not group and not all_hosts
    if local_only and not dry_run and not no_detach and os.environ.get("NAVIG_UPDATE_DETACHED") != "1":
        probe_engine = UpdateEngine(targets=targets, source=source, config=upd_cfg)
        mgr = probe_engine._slot_manager()
        if mgr is not None:
            args = ["update", "run", "--channel", channel, "--no-detach"]
            if force:
                args.append("--force")
            if no_rollback:
                args.append("--no-rollback")
            if no_restart:
                args.append("--no-restart")
            for d in drop:
                args += ["--drop", d]
            if allow_dropping_patches:
                args.append("--allow-dropping-patches")
            if upgrade_deps:
                args.append("--upgrade-deps")
            code = _run_detached(mgr.root, args, json_out=json_out)
            raise typer.Exit(code)

    con = _con()
    if dry_run:
        _p(con, "[dim]DRY RUN: Showing plan — no changes will be made.[/dim]")

    def _progress(node_id: str, step: str, status: str, message: str) -> None:
        icons = {
            "ok": "[green]✓[/green]",
            "fail": "[red]✗[/red]",
            "running": "[dim]…[/dim]",
            "skip": "[dim]–[/dim]",
        }
        icon = icons.get(status, " ")
        msg = f"  {message}" if message else ""
        _p(con, f"  {icon}  [bold]{node_id}[/bold]  [dim]{step}[/dim]{msg}")

    engine = UpdateEngine(targets=targets, source=source, config=upd_cfg)
    result = engine.run(
        dry_run=dry_run,
        force=force,
        skip_backup=skip_backup,
        auto_rollback=not no_rollback,
        channel=channel,
        on_progress=_progress,
        restart=not no_restart,
    )

    if result_file:
        try:
            from navig.platform.paths import resolve_user_path

            resolve_user_path(result_file).write_text(
                json.dumps(result.to_dict(), indent=2), encoding="utf-8"
            )
        except OSError:
            pass  # the exit code still carries the verdict
    if json_out:
        import json as _json

        typer.echo(_json.dumps(result.to_dict(), indent=2))
    else:
        _p(con, "")
        for nr in result.node_results:
            for w in nr.warnings:
                _p(con, f"[yellow][!][/yellow]  [bold]{nr.node_id}[/bold]  {w}")
            if nr.restart_note and not nr.restart_pending:
                _p(con, f"[yellow][!][/yellow]  [bold]{nr.node_id}[/bold]  {nr.restart_note}")
            if nr.rolled_back:
                _p(con, f"[yellow][↺][/yellow]  [bold]{nr.node_id}[/bold]  rolled back — the previous release is live")
        if result.success:
            _p(
                con,
                f"[green][✓][/green]  All nodes updated  [dim]{result.total_elapsed_seconds:.1f}s[/dim]",
            )
        else:
            for nr in result.failed_nodes:
                _p(con, f"[red][✗][/red]  [bold]{nr.node_id}[/bold]  {nr.error}")
            for nr in result.restart_pending_nodes:
                _p(
                    con,
                    f"[yellow][!][/yellow]  [bold]{nr.node_id}[/bold]  installed, but the "
                    f"daemon still runs the old code — {nr.restart_note}",
                )

    if not result.success:
        raise typer.Exit(1)

    # Local update succeeded → offer to refresh the deployed Lighthouse edge + deck.
    if not host and not group and not all_hosts and not dry_run:
        _offer_redeploys(con)


# ---------------------------------------------------------------------------
# navig update rollback
# ---------------------------------------------------------------------------


@update_app.command("rollback")
def update_rollback(
    version: str = typer.Argument(
        ..., help="Version to roll back to (e.g. 2.4.15), or 'previous' for the previous release slot."
    ),
    host: str | None = typer.Option(None, "--host", "-H", help="Target host (default: local)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Roll back NAVIG to a specific version (or, on a slot runtime, to the previous release)."""
    from navig.config import get_config_manager
    from navig.update.targets import TargetResolver

    cm = get_config_manager()
    if not host or host in ("local", "localhost"):
        code = _slot_rollback(cm, version, yes)
        if code is not None:
            raise typer.Exit(code)
    try:
        targets = TargetResolver(cm).resolve(host=host)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    target = targets[0]
    con = _con()

    if not yes:
        _p(
            con,
            f"[yellow]Roll back [bold]{target.node_id}[/bold] to v[bold]{version}[/bold]?[/yellow]",
        )
        confirmed = typer.confirm("Proceed?", default=False)
        if not confirmed:
            _p(con, "[dim]Aborted.[/dim]")
            raise typer.Exit(0)

    from navig.update.lifecycle import UpdateEngine
    from navig.update.sources import PyPISource  # dummy

    engine = UpdateEngine(targets=targets, source=PyPISource())
    try:
        deferred_log = engine._rollback_node(target, version)
    except Exception as exc:
        _p(con, f"[red]Rollback failed: {exc}[/red]")
        raise typer.Exit(1) from exc

    if deferred_log:
        _p(
            con,
            f"[yellow][↺][/yellow]  Windows keeps the running navig.exe locked — the rollback "
            f"to v[bold]{version}[/bold] finishes as soon as this command exits.",
        )
        _p(
            con,
            "  Check in a few seconds: [bold]navig --version[/bold]  "
            f"[dim](log: {deferred_log})[/dim]",
        )
        return
    _p(con, f"[green]✓[/green]  Rolled back to v[cyan]{version}[/cyan]")


# ---------------------------------------------------------------------------
# navig update status
# ---------------------------------------------------------------------------


@update_app.command("status")
def update_status(
    host: str | None = typer.Option(None, "--host", "-H", help="Target host (default: local)."),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show current installed version and update source config."""
    from navig.config import get_config_manager

    cm = get_config_manager()

    import navig as _nav

    current = getattr(_nav, "__version__", "?")
    src_dir = Path(__file__).resolve().parent.parent.parent
    install_type = "git" if _is_navig_git_checkout(src_dir) else "pip"
    src_cfg = cm.get("update.source", {"type": "pypi", "package": "navig"}) or {}
    channel = cm.get("update.channel", "stable") or "stable"

    if host and host not in ("local", "localhost"):
        from navig.update.sources import build_source
        from navig.update.targets import TargetResolver

        try:
            targets = TargetResolver(cm).resolve(host=host)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        target = targets[0]
        try:
            source = build_source(
                src_cfg if isinstance(src_cfg, dict) else {"type": str(src_cfg)},
                channel,
            )
        except Exception as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from exc
        from navig.update.checker import VersionChecker

        vi = VersionChecker(source).check_ssh(target.node_id, target.server_config or {})
        if json_out:
            typer.echo(json.dumps(vi.to_dict(), indent=2))
        else:
            con = _con()
            _p(
                con,
                f"[bold]{vi.node_id}[/bold]  v[cyan]{vi.current}[/cyan]  [dim]({vi.install_type})[/dim]",
            )
        return

    if str(channel).strip().lower() == "wheelhouse":
        # The channel wins over update.source (see engine_inputs): show what an update uses.
        src_cfg = {"type": "wheelhouse"}
    slots = _slot_status(cm)
    data = {
        "node_id": "local",
        "version": current,
        "install_type": install_type,
        "source": src_cfg,
        "channel": channel,
        "slots": slots,
    }
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return

    con = _con()
    if _RICH and con:
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="dim")
        grid.add_column(style="cyan bold")
        grid.add_row("Version", current)
        grid.add_row("Install", install_type)
        grid.add_row("Channel", channel)
        grid.add_row(
            "Source",
            src_cfg.get("type", "pypi") if isinstance(src_cfg, dict) else str(src_cfg),
        )
        grid.add_row("Location", str(src_dir))
        if slots:
            cur = slots.get("current") or {}
            prev = slots.get("previous") or {}
            grid.add_row("Layout", slots.get("layout", "?"))
            grid.add_row("Release", str(cur.get("release_id") or "—"))
            grid.add_row("Previous", str(prev.get("release_id") or "—"))
            grid.add_row("Slots", str(len(slots.get("releases") or [])))
        con.print(Panel(grid, title="[bold]NAVIG[/bold]", border_style="cyan", padding=(0, 2)))
    else:
        print(f"NAVIG  v{current}  ({install_type})  ch={channel}  {src_dir}")


# ---------------------------------------------------------------------------
# navig update history
# ---------------------------------------------------------------------------


@update_app.command("history")
def update_history_cmd(
    limit: int = typer.Option(20, "--limit", "-n", help="How many entries to show."),
    node_id: str | None = typer.Option(None, "--node", help="Filter by node ID."),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show recent update history."""
    from navig.update.history import UpdateHistory

    hist = UpdateHistory()
    entries = hist.read(limit=limit, node_id=node_id)
    if json_out:
        typer.echo(json.dumps(entries, indent=2))
        return

    if not entries:
        typer.echo("No update history found.")
        return

    con = _con()
    if _RICH and con:
        t = Table(show_header=True, header_style="bold dim", border_style="dim")
        t.add_column("Time", style="dim", width=20)
        t.add_column("Node", style="bold")
        t.add_column("From")
        t.add_column("To")
        t.add_column("Ch", width=8)
        t.add_column("Status")
        for e in entries:
            ok_str = "[green]ok[/green]" if e.get("ok") else "[red]fail[/red]"
            if e.get("rolled_back"):
                ok_str = "[yellow]rolled back[/yellow]"
            ts = (e.get("timestamp") or "")[:16].replace("T", " ")
            t.add_row(
                ts,
                e.get("node_id", "?"),
                e.get("old_version", "?"),
                e.get("new_version") or "—",
                e.get("channel", "?"),
                ok_str,
            )
        con.print(t)
    else:
        for e in entries:
            ts = (e.get("timestamp") or "")[:16]
            ok = "ok" if e.get("ok") else "fail"
            print(
                f"{ts}  {e.get('node_id', '?'):20}  "
                f"{e.get('old_version', '?'):12} → {e.get('new_version') or '?':12}  {ok}"
            )


# ---------------------------------------------------------------------------
# navig update nodes
# ---------------------------------------------------------------------------


@update_app.command("nodes")
def update_nodes(
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """List all nodes NAVIG knows about (local + configured hosts)."""
    from navig.config import get_config_manager

    cm = get_config_manager()

    nodes = [{"node_id": "local", "type": "local"}]
    try:
        for name in cm.list_hosts() or []:
            nodes.append({"node_id": name, "type": "ssh"})
    except Exception:  # noqa: BLE001
        pass  # best-effort; failure is non-critical

    if json_out:
        typer.echo(json.dumps(nodes, indent=2))
        return

    con = _con()
    for n in nodes:
        _p(con, f"  [cyan]{n['node_id']:30}[/cyan]  [dim]{n['type']}[/dim]")


# ---------------------------------------------------------------------------
# navig update source
# ---------------------------------------------------------------------------


@update_app.command("source")
def update_source(
    show: bool = typer.Option(True, "--show/--no-show", help="Display current source config."),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Show the configured update source."""
    from navig.config import get_config_manager

    cm = get_config_manager()

    src_cfg = cm.get("update.source", {"type": "pypi", "package": "navig"}) or {}
    channel = cm.get("update.channel", "stable") or "stable"

    # `--no-show` was declared and never read, so it displayed the config anyway. Its one
    # coherent meaning is "resolve the source and say nothing" -- a script checking that a
    # source is configured without wanting the table -- which is what it does now. It is
    # checked before either renderer: `--json` picks the format, it does not undo silence.
    if not show:
        return

    if json_out:
        typer.echo(json.dumps({"source": src_cfg, "channel": channel}, indent=2))
        return

    con = _con()
    if isinstance(src_cfg, dict):
        for k, v in src_cfg.items():
            _p(con, f"  [dim]{k:20}[/dim]  {v}")
    else:
        _p(con, f"  {src_cfg}")
    _p(con, f"  [dim]{'channel':20}[/dim]  {channel}")


# ---------------------------------------------------------------------------
# Release slots — detached apply, rollback, status
# ---------------------------------------------------------------------------


def _run_detached(root: Path, args: list[str], *, json_out: bool = False, timeout_s: float = 2400.0) -> int:
    """Run ``navig <args>`` as a transient ``systemd --user`` unit and follow its log.

    The slot pipeline restarts the daemon and may run for minutes. Run inline over SSH, a
    dropped connection (or the restart tearing down a session) would kill it between the
    swap and the health gate, the one moment it must not stop. As its own unit it finishes
    regardless; this process only watches.
    """
    import datetime as _dt

    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    unit = f"navig-update-{stamp}"
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"{unit}.log"
    result = logs / f"{unit}.json"
    passthrough = [f"--setenv={k}={v}" for k, v in os.environ.items() if k.startswith("NAVIG_")]
    cmd = [
        "systemd-run", "--user", "--collect", "--quiet", f"--unit={unit}",
        "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}",
        "--setenv=NAVIG_UPDATE_DETACHED=1", "--setenv=PYTHONUNBUFFERED=1", "--setenv=COLUMNS=120",
        *passthrough,
        sys.executable, "-m", "navig", *args, "--result-file", str(result),
    ]
    con = _con()
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        _p(con, f"[red][✗][/red]  could not start the update unit: {(r.stderr or r.stdout).strip()[:200]}")
        return 1
    if not json_out:
        _p(con, f"[dim]Running as unit {unit} (survives this session) · log: {log}[/dim]")
    pos = 0
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with open(log, encoding="utf-8", errors="replace") as fh:
                fh.seek(pos)
                chunk = fh.read()
                pos = fh.tell()
        except OSError:
            chunk = ""
        if chunk and not json_out:
            sys.stdout.write(chunk)
            sys.stdout.flush()
        state = subprocess.run(
            ["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace"
        ).stdout.strip()
        if state not in ("active", "activating", "deactivating", "reloading"):
            break
        time.sleep(1.0)
    else:
        _p(con, f"[yellow][!][/yellow]  still running after {int(timeout_s)}s — follow: journalctl --user -u {unit}")
        return 1
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _p(con, f"[red][✗][/red]  the update unit ended without a result — see {log}")
        return 1
    if json_out:
        typer.echo(json.dumps(data, indent=2))
    return 0 if data.get("success") else 1


def _slot_status(cm) -> dict | None:
    """Slot layout facts for ``update status`` — None off a runtime layout (dev checkout, Windows)."""
    if sys.platform == "win32":
        return None
    from navig.update.slots import SlotManager, runtime_dir_from_prefix

    root = runtime_dir_from_prefix()
    mgr = SlotManager(root)
    layout = mgr.layout()
    if layout == "missing":
        return None
    legacy = sorted(p.name for p in root.glob("venv.pre-*") if p.is_dir())
    return {
        "runtime": str(root),
        "layout": layout,
        "current": mgr.current_release(),
        "previous": mgr.previous_release(),
        "releases": [p.name for p in mgr.list_releases()],
        "legacy_backups": legacy,
    }


def _slot_rollback(cm, version: str, yes: bool) -> int | None:
    """Swap back to the previous release slot. None when this runtime is not slotted."""
    from navig.update.lifecycle import UpdateEngine
    from navig.update.slots import ReleaseSpec, SlotError
    from navig.update.sources import PyPISource

    upd_cfg = cm.get("update", {}) or {}
    mgr = UpdateEngine(targets=[], source=PyPISource(), config=upd_cfg if isinstance(upd_cfg, dict) else {})._slot_manager()
    if mgr is None or mgr.layout() != "slots":
        return None
    prev = mgr.previous_release()
    if not mgr.previous.exists() or not prev:
        if version == "previous":
            _p(_con(), "[red][✗][/red]  no previous release slot to roll back to")
            return 1
        return None
    if version != "previous" and version not in (prev.get("version"), prev.get("release_id")):
        return None  # a specific older version: the in-place path handles it
    con = _con()
    cur = mgr.current_release() or {}
    if not yes:
        _p(con, f"[yellow]Roll back {cur.get('release_id', '?')} → {prev.get('release_id', '?')}?[/yellow]")
        if not typer.confirm("Proceed?", default=False):
            _p(con, "[dim]Aborted.[/dim]")
            return 0
    came_from = mgr.venv.resolve()
    target = mgr.previous.resolve()
    spec = ReleaseSpec(release_id=prev.get("release_id") or target.name, version=prev.get("version") or "")
    try:
        with mgr.locked():
            mgr.swap(target)
            # Past the swap every failure goes back, a restart that fails or hangs included:
            # the runtime must never be left pointing at a release nobody saw healthy.
            try:
                mgr.restart()
                ok, detail = mgr.health_gate(spec)
            except SlotError as exc:
                ok, detail = False, str(exc)
            if not ok:
                kept = cur.get("release_id") or came_from.name
                mgr.swap(came_from)
                try:
                    mgr.restart()
                except SlotError as exc:
                    _p(con, f"[red][✗][/red]  previous release unhealthy ({detail}) — back on {kept}, "
                            f"but its restart failed too: {exc}")
                    return 1
                _p(con, f"[red][✗][/red]  previous release unhealthy ({detail}) — kept {kept}")
                return 1
    except SlotError as exc:
        _p(con, f"[red][✗][/red]  {exc}")
        return 1
    _p(con, f"[green]✓[/green]  Rolled back to {spec.release_id}  [dim]{detail}[/dim]")
    return 0


# ---------------------------------------------------------------------------
# navig update build / push / prune — the wheelhouse channel
# ---------------------------------------------------------------------------


def _host_server_config(cm, host: str) -> dict:
    from navig.update.targets import TargetResolver

    targets = TargetResolver(cm).resolve(host=host)
    if not targets or targets[0].is_local:
        raise ValueError(f"{host} is not a remote host")
    return targets[0].server_config or {}


@update_app.command("build")
def update_build(
    host: str | None = typer.Option(
        None, "--host", "-H", help="Include every navig plugin installed on this host."
    ),
    plugin: list[str] = typer.Option([], "--plugin", "-p", help="Also build this plugin (repeatable)."),
    ref: str = typer.Option("origin/main", "--ref", help="Commit or branch to build."),
    repo: str | None = typer.Option(None, "--repo", help="Labs checkout (default: the current directory's)."),
    no_fetch: bool = typer.Option(False, "--no-fetch", help="Do not `git fetch` before resolving --ref."),
    json_out: bool = typer.Option(False, "--json", help="Output the manifest as JSON."),
) -> None:
    """Build a wheelhouse: core + plugins from one clean commit, hashed into a manifest."""
    from navig.config import get_config_manager
    from navig.platform.paths import invocation_cwd, resolve_user_path
    from navig.remote import RemoteOperations
    from navig.update.build import build_wheelhouse, labs_root, remote_dists
    from navig.update.wheelhouse import WheelhouseError

    cm = get_config_manager()
    con = _con()
    try:
        root = labs_root(resolve_user_path(repo) if repo else invocation_cwd())
        names = list(plugin)
        if host:
            names += remote_dists(_host_server_config(cm, host), RemoteOperations(cm))
        elif not names:
            _p(con, "[yellow][!][/yellow]  core only — pass --host <name> to include that host's plugins")
        manifest, unsourced = build_wheelhouse(
            root, ref=ref, names=names, uv=_find_uv(), fetch=not no_fetch,
            on_step=None if json_out else (lambda m: _p(con, f"  [dim]…[/dim]  {m}")),
        )
    except (WheelhouseError, ValueError, subprocess.TimeoutExpired) as exc:
        _p(con, f"[red][✗][/red]  {exc}")
        raise typer.Exit(1) from exc
    if json_out:
        typer.echo(json.dumps(manifest.to_dict() | {"path": str(manifest.path), "unsourced": unsourced}, indent=2))
        return
    if _RICH and con:
        t = Table(box=None, show_header=True, padding=(0, 2), header_style="bold dim")
        t.add_column("Wheel", no_wrap=True)
        t.add_column("Version", no_wrap=True, style="cyan")
        t.add_column("sha256", no_wrap=True, style="dim")
        for w in manifest.wheels:
            t.add_row(w.name, w.version, w.sha256[:12])
        con.print(t)
    _p(con, f"[green]✓[/green]  Wheelhouse [bold]{manifest.id}[/bold]  [dim]{manifest.path}[/dim]")
    for name in unsourced:
        _p(con, f"[dim]  ○ {name}: no source in labs — the host keeps its installed copy[/dim]")
    if host:
        _p(con, f"[dim]Next step: navig update push --host {host}[/dim]")


@update_app.command("push")
def update_push(
    host: str = typer.Option(..., "--host", "-H", help="Host to copy the wheelhouse to."),
    release_id: str | None = typer.Option(None, "--id", help="Wheelhouse id (default: the newest)."),
    build: bool = typer.Option(False, "--build", help="Build one first (core + the host's plugins, from origin/main)."),
    allow_older: bool = typer.Option(
        False, "--allow-older", help="Push even though the build does not contain the commit the host runs."
    ),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Copy a verified wheelhouse to a host (hidden until every hash checks out there).

    Refuses a build that does not contain the commit the host already runs — shipping a
    stale ``main`` once silently removed the Feed from the live brain.
    """
    from navig.config import get_config_manager
    from navig.platform.paths import invocation_cwd
    from navig.remote import RemoteOperations
    from navig.update.build import (
        build_wheelhouse,
        contains_commit,
        labs_root,
        push_wheelhouse,
        remote_commit,
        remote_dists,
    )
    from navig.update.wheelhouse import (
        WheelhouseError,
        default_root,
        latest_manifest,
        read_manifest,
        verify,
    )

    cm = get_config_manager()
    con = _con()
    ops = RemoteOperations(cm)
    say = None if json_out else (lambda m: _p(con, f"  [dim]…[/dim]  {m}"))
    try:
        server = _host_server_config(cm, host)
        if build:
            manifest, _unsourced = build_wheelhouse(
                labs_root(invocation_cwd()), names=remote_dists(server, ops), uv=_find_uv(), on_step=say
            )
        elif release_id:
            manifest = read_manifest(default_root() / release_id)
        else:
            manifest = latest_manifest()
            if manifest is None:
                raise WheelhouseError("no local wheelhouse — run: navig update build --host " + host)
        verify(manifest)
        installed = remote_commit(server, ops)
        if not installed and say:
            say(f"{host} cannot report the commit it runs — check by hand that this build is not older")
        if installed and manifest.commit and not allow_older:
            contained = contains_commit(labs_root(invocation_cwd()), manifest.commit, installed)
            if contained is False:
                raise WheelhouseError(
                    f"{host} runs {installed[:9]}, which {manifest.commit[:9]} does not contain — "
                    "this would move the host BACKWARDS. Build from a newer ref, or pass --allow-older."
                )
            if contained is None and say:
                say(f"{host} runs {installed[:9]}, unknown to this checkout — cannot prove the build is newer")
        remote_dir = push_wheelhouse(manifest, server, ops, on_step=say)
    except (WheelhouseError, ValueError, subprocess.TimeoutExpired) as exc:
        _p(con, f"[red][✗][/red]  {exc}")
        raise typer.Exit(1) from exc
    if json_out:
        typer.echo(json.dumps({"id": manifest.id, "host": host, "remote_dir": remote_dir}, indent=2))
        return
    _p(con, f"[green]✓[/green]  {manifest.id} → {host}:{remote_dir}")
    _p(con, f"[dim]Next step: navig update run --host {host} --channel wheelhouse[/dim]")


@update_app.command("prune")
def update_prune(
    keep: int = typer.Option(2, "--keep", help="Release slots / wheelhouses to keep (min 2 slots)."),
    legacy: bool = typer.Option(
        False, "--legacy", help="Also delete pre-slot venv backups (venv.pre-*) left by hand updates."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Delete without asking."),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Delete old release slots and wheelhouses. Never the live release or the previous one."""
    from navig.update.slots import SlotManager, _dir_size, runtime_dir_from_prefix
    from navig.update.wheelhouse import list_manifests

    con = _con()
    root = runtime_dir_from_prefix()
    mgr = SlotManager(root, keep=keep)
    live = mgr.venv.resolve() if mgr.venv.exists() else None
    prev = mgr.previous.resolve() if mgr.previous.exists() else None
    slots = mgr.list_releases()
    removable = [s for s in slots if s.resolve() not in {live, prev}][: max(0, len(slots) - mgr.keep)]
    houses = list_manifests()
    old_houses = [m.path for m in houses[: max(0, len(houses) - max(1, keep))] if m.path]
    legacy_dirs = sorted(p for p in root.glob("venv.pre-*") if p.is_dir()) if legacy else []
    doomed = [*removable, *old_houses, *legacy_dirs]
    sizes = {str(p): _dir_size(p) for p in doomed}
    if json_out and not yes:
        typer.echo(json.dumps({"would_delete": sizes}, indent=2))
        return
    if not doomed:
        _p(con, "[green]✓[/green]  nothing to prune")
        return
    total = sum(sizes.values())
    for p in doomed:
        _p(con, f"  [dim]−[/dim] {p}  [dim]{sizes[str(p)] // 2**20} MiB[/dim]")
    if not yes and not typer.confirm(f"Delete {len(doomed)} director{'y' if len(doomed) == 1 else 'ies'} ({total // 2**20} MiB)?", default=False):
        _p(con, "[dim]Aborted.[/dim]")
        return
    for p in doomed:
        shutil.rmtree(p, ignore_errors=True)
    if json_out:
        typer.echo(json.dumps({"deleted": sizes}, indent=2))
        return
    _p(con, f"[green]✓[/green]  freed {total // 2**20} MiB")


# ---------------------------------------------------------------------------
# navig update system — OS packages + container images (read-only)
# ---------------------------------------------------------------------------


@update_app.command("system")
def update_system(
    host: list[str] = typer.Option(
        [], "--host", "-H", help="Host to check (repeatable; default: update.watch_hosts, else this machine)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Output JSON."),
) -> None:
    """Pending OS packages (security first), reboot-required, and unpinned container images.

    Read-only: NAVIG reports, unattended-upgrades applies. ``apt list --upgradable`` reads
    the local package lists, so this never locks dpkg or touches the network.
    """
    from navig.config import get_config_manager
    from navig.update.system import collect_many

    cm = get_config_manager()
    hosts: list[str | None] = list(host) or list((cm.get("update", {}) or {}).get("watch_hosts") or []) or [None]
    rows = collect_many(hosts)
    if json_out:
        typer.echo(json.dumps([r.to_dict() for r in rows], indent=2))
        raise typer.Exit(1 if any(r.errors and r.upgradable is None for r in rows) else 0)
    con = _con()
    if _RICH and con:
        t = Table(box=None, show_header=True, padding=(0, 2), header_style="bold dim")
        t.add_column("Host", no_wrap=True, style="bold")
        t.add_column("Packages", no_wrap=True)
        t.add_column("Security", no_wrap=True)
        t.add_column("Reboot", no_wrap=True)
        t.add_column("Containers", no_wrap=True)
        t.add_column("Notes")
        for r in rows:
            pk = "[dim]○ —[/dim]" if r.upgradable is None else (f"{r.upgradable} pending" if r.upgradable else "[green]● current[/green]")
            sec = "[dim]—[/dim]" if r.security is None else (f"[red]✗ {r.security}[/red]" if r.security else "[green]0[/green]")
            if r.reboot_required:
                age = f" {r.reboot_age_days:g}d" if r.reboot_age_days is not None else ""
                rb = f"[yellow]▲ required{age}[/yellow]"
            else:
                rb = "[dim]no[/dim]"
            if not r.docker:
                ct = "[dim]no docker[/dim]"
            elif r.containers is None:
                ct = "[dim]○ —[/dim]"
            else:
                ct = f"{r.containers} running" + (f", [yellow]{len(r.unpinned)} unpinned[/yellow]" if r.unpinned else "")
            notes = "; ".join([*r.unpinned, *r.errors])
            t.add_row(r.host, pk, sec, rb, ct, notes)
        con.print(t)
    else:
        for r in rows:
            print(json.dumps(r.to_dict()))
    if any(r.security for r in rows):
        _p(con, "[dim]Next step: unattended-upgrades applies security updates daily — or apply now on the host: sudo unattended-upgrade[/dim]")
    elif any(r.unpinned for r in rows):
        _p(con, "[dim]Next step: pin those images to a version tag or digest[/dim]")
