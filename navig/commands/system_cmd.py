"""navig system — system-level information and maintenance commands."""
from __future__ import annotations

import platform

import typer
from rich.table import Table

from navig.console_helper import get_console
from navig.platform.paths import config_dir

system_app = typer.Typer(help="System information and maintenance", no_args_is_help=False)
console = get_console()


def _register_context_menu() -> None:
    """Mount ``navig system context-menu`` (Windows context-menu manager).

    Registered from ``system_app`` rather than as a top-level group so the manager
    sits where Windows management already lives; the import is lazy so a broken
    optional dependency can never stop ``navig system info`` from working.
    """
    try:
        from navig.commands.context_menu_cmd import context_menu_app
    except Exception:  # noqa: BLE001 — a missing sub-app must not break `navig system`
        return
    system_app.add_typer(context_menu_app, name="context-menu")


_register_context_menu()


def _register_tuneup() -> None:
    """Mount ``navig system tuneup | updates | startup | junk``."""
    from navig.commands.system_tuneup import register

    register(system_app)


_register_tuneup()


def _register_perf() -> None:
    """Mount ``navig system perf``."""
    from navig.commands.system_perf import perf_app

    system_app.add_typer(perf_app, name="perf")


_register_perf()


def _register_freeze() -> None:
    """Mount ``navig system freeze``; a failure must never break ``navig system``."""
    try:
        from navig.commands.freeze_cmd import freeze_app
    except Exception:  # noqa: BLE001
        return
    system_app.add_typer(freeze_app, name="freeze")


_register_freeze()


def _render_system_overview() -> None:
    """Print the system overview table.

    Split out of the Typer callback so `system info` can reuse it. It used to call
    ``system_default(None)`` — with a ``# type: ignore[arg-type]`` over the very mismatch
    that made it crash: the callback's first statement dereferences ``ctx``, so
    ``navig system info`` raised ``AttributeError: 'NoneType' object has no attribute
    'invoked_subcommand'`` every single time.
    """
    table = Table(title="System Information")
    table.add_column("Key", style="cyan")
    table.add_column("Value")

    uname = platform.uname()
    rows = [
        ("OS", f"{uname.system} {uname.release}"),
        ("Machine", uname.machine),
        ("Processor", uname.processor or "(unknown)"),
        ("Python", platform.python_version()),
        ("Node", uname.node),
    ]
    for key, value in rows:
        table.add_row(key, value)

    console.print(table)


@system_app.callback(invoke_without_command=True)
def system_default(ctx: typer.Context):
    """Show system overview."""
    if ctx.invoked_subcommand:
        return
    _render_system_overview()


@system_app.command("info")
def system_info():
    """Show detailed system information."""
    _render_system_overview()


@system_app.command("clean")
def system_clean(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
):
    """Clean NAVIG caches and temporary files."""
    import shutil

    targets = [
        config_dir() / "cache",
        config_dir() / "__pycache__",
    ]
    if not yes:
        for t in targets:
            if t.exists():
                console.print(f"  Would remove: {t}")
        typer.confirm("Proceed?", abort=True)
    for t in targets:
        if t.exists():
            shutil.rmtree(t, ignore_errors=True)
            console.print(f"[green]Removed:[/green] {t}")
