"""navig debug — toggle debug mode, show log sizes, open log files."""
from __future__ import annotations

import typer

from navig.console_helper import get_console
from navig.platform.paths import config_dir, debug_log_path, log_dir

debug_app = typer.Typer(help="Debug mode and observability tools", no_args_is_help=False)
console = get_console()


def _configured_override():
    """The config's ``debug_log_path`` override — the same resolver the writer uses."""
    try:
        from navig.cli.middleware import configured_debug_log_path

        return configured_debug_log_path()
    except Exception:  # noqa: BLE001 — an unreadable config falls back to the default
        return None


def _debug_log():
    """The file the debug logger actually writes: the config override, else the default."""
    return _configured_override() or debug_log_path()


@debug_app.callback(invoke_without_command=True)
def debug_default(ctx: typer.Context):
    """Show debug log info."""
    if ctx.invoked_subcommand:
        return
    debug_log = _debug_log()
    if debug_log.exists():
        size = debug_log.stat().st_size
        console.print(f"[cyan]debug.log[/cyan]  {size:,} bytes  [dim]{debug_log}[/dim]")
    else:
        console.print("[dim]No debug.log found.[/dim]")
    # Two log dirs genuinely exist: the canonical one (log_dir(), where debug/daemon logs
    # are written) and config_dir()/logs (crash reports, remediation.log). List both —
    # this command previously listed only the latter and reported the debug log from a
    # path nothing writes to, so it always said "No debug.log found".
    seen: set = set()
    for d in (log_dir(), config_dir() / "logs"):
        if not d.exists() or d in seen:
            continue
        seen.add(d)
        entries = sorted(d.glob("*.json")) + sorted(d.glob("*.log")) + sorted(d.glob("*.jsonl"))
        if not entries:
            continue
        console.print(f"[dim]{d}[/dim]")
        for f in entries[:10]:
            console.print(f"  [dim]{f.name}[/dim]  {f.stat().st_size:,} B")


@debug_app.command("tail")
def debug_tail(lines: int = typer.Option(50, "--lines", "-n", help="Lines to tail")):
    """Tail the NAVIG debug log."""
    debug_log = _debug_log()
    if not debug_log.exists():
        console.print("[yellow]No debug.log found.[/yellow]")
        return
    all_lines = debug_log.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in all_lines[-lines:]:
        console.print(line)


@debug_app.command("clear")
def debug_clear(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
):
    """Clear the NAVIG debug log."""
    debug_log = _debug_log()
    if not debug_log.exists():
        console.print("[dim]Nothing to clear.[/dim]")
        return
    if not yes:
        typer.confirm("Clear debug.log?", abort=True)
    debug_log.write_text("", encoding="utf-8")
    console.print("[green]debug.log cleared.[/green]")
