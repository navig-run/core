"""``navig system tuneup | updates | startup | junk``: look after this PC.

Looking is the default; nothing changes without ``--apply`` (or an explicit
``startup off|on``). The decisions live in :mod:`navig.platform.tuneup`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import typer

from navig import console_helper as ch

startup_app = typer.Typer(
    help="See and choose which programs start with Windows.",
    invoke_without_command=True,
    no_args_is_help=False,
)

_JSON = typer.Option(False, "--json", help="Print machine-readable JSON")
_YES = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation")


def register(system_app: typer.Typer) -> None:
    system_app.command("tuneup")(tuneup)
    system_app.command("updates")(updates)
    system_app.command("junk")(junk)
    system_app.add_typer(startup_app, name="startup")


def _fail(exc: Exception) -> typer.Exit:
    ch.error(str(exc))
    return typer.Exit(1)


def _table(*columns: tuple[str, dict]):  # noqa: ANN202
    table = ch.Table(box=None, show_header=True, padding=(0, 2))
    for title, options in columns:
        table.add_column(title, **options)
    return table


def _confirm(question: str, yes: bool) -> None:
    if not yes:
        typer.confirm(question, abort=True)


def _show_upgrades(rows: list) -> None:
    table = _table(
        ("Program", {}),
        ("Id", {"no_wrap": True, "style": "cyan"}),
        ("Installed", {"no_wrap": True}),
        ("Available", {"no_wrap": True, "style": "green"}),
    )
    for row in rows:
        table.add_row(row.name, row.id, row.version, row.available)
    ch.console.print(table)


def updates(
    apply: bool = typer.Option(False, "--apply", help="Install the updates"),
    only: list[str] = typer.Option([], "--only", help="Update just this id (repeatable)"),
    skip: list[str] = typer.Option([], "--skip", help="Leave this id alone (repeatable)"),
    yes: bool = _YES,
    json_out: bool = _JSON,
) -> None:
    """List programs with a newer version, and install them with --apply (Windows)."""
    from navig.platform import tuneup as engine

    try:
        found = engine.list_upgrades()
    except engine.TuneupError as exc:
        raise _fail(exc) from exc

    wanted, unwanted = {i.lower() for i in only}, {i.lower() for i in skip}
    missing = wanted - {r.id.lower() for r in found}
    if missing:
        raise _fail(ValueError(f"no update waiting for: {', '.join(sorted(missing))}"))
    chosen = [
        r
        for r in found
        if r.id.lower() not in unwanted and (r.id.lower() in wanted if wanted else r.certain)
    ]
    unsure = [r for r in found if not r.certain and r not in chosen and r.id.lower() not in unwanted]

    if not apply:
        if json_out:
            ch.emit_json({"updates": [asdict(r) for r in chosen], "unsure": [asdict(r) for r in unsure]})
            return
        if chosen:
            _show_upgrades(chosen)
        else:
            ch.success("Every program is up to date")
        if unsure:
            ch.dim(f"Left out, winget is not sure which package they are: {', '.join(r.id for r in unsure)}")
        if chosen:
            ch.info("Install them: navig system updates --apply")
        return

    if json_out and not yes:
        raise _fail(ValueError("--json --apply also needs --yes: it cannot ask"))
    if chosen and not json_out:
        _show_upgrades(chosen)
        ch.dim("Open programs may be closed by their own installer. Save your work first.")
        _confirm(f"Update {len(chosen)} program(s)?", yes)
    results = []
    for number, row in enumerate(chosen, 1):
        if not json_out:
            ch.step(f"[{number}/{len(chosen)}] {row.name} {row.version} → {row.available}")
        result = engine.upgrade(row.id)
        results.append(result)
        if not json_out:
            line = result.state + (f": {result.detail}" if result.detail else "")
            (ch.success if result.ok else ch.warning)(line)
    failed = [r for r in results if not r.ok]
    if json_out:
        ch.emit_json({"results": [asdict(r) for r in results], "unsure": [asdict(r) for r in unsure]})
    else:
        ch.info(f"{len(results) - len(failed)} updated, {len(failed)} not updated")
    if failed:
        raise typer.Exit(1)


def junk(
    apply: bool = typer.Option(False, "--apply", help="Delete the files"),
    yes: bool = _YES,
    json_out: bool = _JSON,
) -> None:
    """Measure temporary files and caches, and delete them with --apply."""
    from navig.platform import tuneup as engine

    targets = engine.junk_targets()
    reports = [engine.measure_junk(t) for t in targets]
    if apply and json_out and not yes:
        raise _fail(ValueError("--json --apply also needs --yes: it cannot ask"))
    if not json_out:
        table = _table(
            ("What", {"no_wrap": True}),
            ("Size", {"no_wrap": True, "justify": "right"}),
            ("Files", {"no_wrap": True, "justify": "right"}),
            ("Where", {"style": "dim"}),
        )
        for r in reports:
            table.add_row(r.name, ch.format_bytes(r.bytes), str(r.files), r.path)
        ch.console.print(table)
        ch.dim("Downloads, the desktop and documents are never touched.")
    total = sum(r.bytes for r in reports)
    if not apply:
        if json_out:
            ch.emit_json({"junk": [asdict(r) for r in reports], "bytes": total})
        elif total:
            ch.info(f"Free {ch.format_bytes(total)}: navig system junk --apply")
        return
    if not json_out:
        _confirm(f"Delete {ch.format_bytes(total)}? This cannot be undone.", yes)
    cleaned = [engine.clean_junk(t) for t in targets]
    freed = sum(r.bytes for r in cleaned)
    if json_out:
        ch.emit_json({"cleaned": [asdict(r) for r in cleaned], "bytes": freed})
        return
    ch.success(f"Freed {ch.format_bytes(freed)}")
    if freed < total:
        ch.dim(f"{ch.format_bytes(total - freed)} is in use or protected and stayed.")


@startup_app.callback()
def startup_default(ctx: typer.Context) -> None:
    """See and choose which programs start with Windows."""
    if ctx.invoked_subcommand is None:
        startup_list(json_out=False)


@startup_app.command("list")
def startup_list(json_out: bool = _JSON) -> None:
    """List programs that start with Windows."""
    from navig.platform import tuneup as engine

    try:
        entries = engine.list_startup()
    except engine.TuneupError as exc:
        raise _fail(exc) from exc
    if json_out:
        ch.emit_json({"startup": [asdict(e) for e in entries]})
        return
    table = _table(
        ("Program", {}),
        ("Starts", {"no_wrap": True}),
        ("For", {"no_wrap": True}),
    )
    for e in entries:
        state = "[green]● on[/green]" if e.enabled else "[dim]○ off[/dim]"
        table.add_row(e.name, state, "you" if e.scope == "user" else "everyone")
    ch.console.print(table)
    ch.info("Switch one off: navig system startup off <name>")


def _switch(names: list[str], enabled: bool) -> None:
    from navig.platform import tuneup as engine

    try:
        entries = engine.list_startup()
        # Resolve every name first, so a typo changes nothing.
        chosen = [engine.find_startup(n, entries) for n in names]
        for entry in chosen:
            engine.set_startup(entry, enabled)
            ch.success(f"{entry.name} {'starts' if enabled else 'no longer starts'} with Windows")
    except engine.TuneupError as exc:
        raise _fail(exc) from exc


@startup_app.command("off")
def startup_off(names: list[str] = typer.Argument(..., help="Program name, or part of it")) -> None:
    """Stop programs from starting with Windows (undo with 'on')."""
    _switch(names, False)
    ch.dim("Undo: navig system startup on <name>")


@startup_app.command("on")
def startup_on(names: list[str] = typer.Argument(..., help="Program name, or part of it")) -> None:
    """Let programs start with Windows again."""
    _switch(names, True)


def tuneup(json_out: bool = _JSON) -> None:
    """Check this PC: memory, disk, updates, start-up programs and junk. Changes nothing."""
    from navig.platform import tuneup as engine

    unknown: dict[str, str] = {}

    def ask(topic: str, question):  # noqa: ANN001, ANN202
        try:
            return question()
        except engine.TuneupError as exc:
            unknown[topic] = str(exc)
            return []

    def measure():  # noqa: ANN202
        return [engine.measure_junk(t, budget=8) for t in engine.junk_targets()]

    if not json_out:
        ch.dim("Checking this PC, up to a minute...")
    # Three slow questions that share nothing: ask them at the same time.
    with ThreadPoolExecutor(max_workers=3) as pool:
        asked_updates = pool.submit(ask, "updates", engine.list_upgrades)
        asked_memory = pool.submit(ask, "memory", engine.top_memory)
        asked_junk = pool.submit(measure)
        starting = [e for e in ask("startup", engine.list_startup) if e.enabled]
        health = engine.health()
        waiting = [r for r in asked_updates.result() if r.certain]
        memory = asked_memory.result()
        junk_found = asked_junk.result()
    junk_bytes = sum(r.bytes for r in junk_found)
    at_least = "" if all(r.complete for r in junk_found) else "at least "

    if json_out:
        ch.emit_json(
            {
                "health": health,
                "top_memory": [{"program": n, "processes": c, "bytes": b} for n, c, b in memory],
                "updates": None if "updates" in unknown else [asdict(r) for r in waiting],
                "startup": None if "startup" in unknown else [asdict(e) for e in starting],
                "junk_bytes": junk_bytes,
                "junk_complete": not at_least,
                "unknown": unknown,
            }
        )
        return

    table = _table(("Check", {"no_wrap": True}), ("Now", {}), ("Next step", {"no_wrap": True, "style": "cyan"}))
    heavy = ", ".join(f"{n} {ch.format_bytes(b)}" for n, _, b in memory[:3])
    table.add_row(
        "Memory",
        f"{ch.format_bytes(int(health['memory_free']))} free of {ch.format_bytes(int(health['memory_total']))}"
        + (f" (most used: {heavy})" if heavy else ""),
        "",
    )
    table.add_row(
        "Disk",
        f"{ch.format_bytes(int(health['disk_free']))} free of {ch.format_bytes(int(health['disk_total']))}",
        "",
    )
    table.add_row(
        "Last restart", f"{health['uptime_days']:g} days ago", "restart it" if health["uptime_days"] > 14 else ""
    )
    table.add_row(
        "Updates",
        f"[yellow]not checked: {unknown['updates']}[/yellow]" if "updates" in unknown else f"{len(waiting)} waiting",
        "navig system updates --apply" if waiting else "",
    )
    table.add_row(
        "Start-up",
        f"[yellow]not checked: {unknown['startup']}[/yellow]"
        if "startup" in unknown
        else f"{len(starting)} programs start with Windows",
        "navig system startup" if starting else "",
    )
    table.add_row("Junk", at_least + ch.format_bytes(junk_bytes), "navig system junk --apply" if junk_bytes else "")
    ch.console.print(table)
    ch.dim("Nothing was changed.")
