"""``navig system perf``: a few Windows speed settings, reversible.

Looking is the default. The decisions live in :mod:`navig.platform.perf_tuner`.
"""

from __future__ import annotations

from dataclasses import asdict

import typer

from navig import console_helper as ch

perf_app = typer.Typer(
    help="See and change a few Windows speed settings, reversibly (Windows).",
    invoke_without_command=True,
    no_args_is_help=False,
)

_TARGET = typer.Option("all", "--target", "-t", help="all, power, kernel, gpu or fx")
_DRY = typer.Option(False, "--dry-run", help="Show what would change")
_YES = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation")
_JSON = typer.Option(False, "--json", help="Print machine-readable JSON")

_STATUS = {
    "changed": "[green]● changed[/green]",
    "already": "[dim]○ already set[/dim]",
    "preview": "[cyan]○ would change[/cyan]",
    "failed": "[red]✗ not changed[/red]",
}


def _fail(message: str) -> typer.Exit:
    ch.error(message)
    return typer.Exit(1)


def _plain(value: object) -> str:
    if value is None:
        return "not set"
    return value.hex(" ") if isinstance(value, bytes) else str(value)


@perf_app.callback()
def look(ctx: typer.Context, json_out: bool = _JSON) -> None:
    """Show the speed settings and what each one is now. Changes nothing."""
    if ctx.invoked_subcommand:
        return
    from navig.platform import perf_tuner as engine

    try:
        found = engine.scan()
    except (engine.TuneupError, OSError) as exc:
        raise _fail(str(exc)) from exc
    if json_out:
        ch.emit_json({"settings": [{**asdict(f), "current": _plain(f.current)} for f in found]})
        return
    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Target", no_wrap=True, style="cyan")
    table.add_column("Setting")
    table.add_column("Now", no_wrap=True)
    table.add_column("Fast", no_wrap=True)
    table.add_column("Needs", no_wrap=True)
    for f in found:
        table.add_row(
            f.target,
            f.label,
            _plain(f.current),
            "[green]● yes[/green]" if f.good else "[dim]○ no[/dim]",
            "administrator" if f.needs_admin else "",
        )
    ch.console.print(table)
    if any(not f.good for f in found):
        ch.info("Preview the changes: navig system perf apply --dry-run")
        ch.dim("The power target uses more battery on a laptop.")
    else:
        ch.success("Every setting is already on")


def _report(changes: list, json_out: bool, nothing: str) -> None:
    if json_out:
        ch.emit_json({"changes": [asdict(c) for c in changes]})
    elif not changes:
        ch.info(nothing)
    else:
        table = ch.Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Target", no_wrap=True, style="cyan")
        table.add_column("Setting")
        table.add_column("Result", no_wrap=True)
        table.add_column("Note")
        for c in changes:
            note = c.detail or (f"{c.after} to see it" if c.after and c.status != "already" else "")
            table.add_row(c.target, c.label, _STATUS[c.status], note)
        ch.console.print(table)
    if any(c.status == "failed" for c in changes):
        raise typer.Exit(1)


def _run(
    verb: str, target: str, dry_run: bool, yes: bool, json_out: bool, question: str, nothing: str
) -> None:
    from navig.platform import perf_tuner as engine

    act = getattr(engine, verb)
    if json_out and not (yes or dry_run):
        raise _fail("--json also needs --yes or --dry-run: it cannot ask")
    try:
        plan = act(target, dry_run=True)
        waiting = [c for c in plan if c.status == "preview"]
        if dry_run or not waiting:
            _report(plan, json_out, nothing)
            return
        if not yes:
            _report(plan, False, nothing)
            typer.confirm(question.format(n=len(waiting)), abort=True)
        _report(act(target), json_out, nothing)
    except (engine.TuneupError, OSError) as exc:
        raise _fail(str(exc)) from exc


@perf_app.command("apply")
def apply(
    target: str = _TARGET, dry_run: bool = _DRY, yes: bool = _YES, json_out: bool = _JSON
) -> None:
    """Switch the speed settings on. The old values are kept for 'revert'."""
    _run("apply", target, dry_run, yes, json_out, "Change {n} setting(s)?", "Nothing to change")


@perf_app.command("revert")
def revert(
    target: str = _TARGET, dry_run: bool = _DRY, yes: bool = _YES, json_out: bool = _JSON
) -> None:
    """Put back exactly what 'apply' changed."""
    _run(
        "revert",
        target,
        dry_run,
        yes,
        json_out,
        "Put back {n} setting(s)?",
        "'apply' has changed nothing here",
    )
