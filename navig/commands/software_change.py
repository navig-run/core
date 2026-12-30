"""``navig software remove`` and ``update``. Both preview unless ``--apply`` is given."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys

import typer

from navig import console_helper as ch


def _need_windows() -> None:
    if sys.platform != "win32":
        ch.error("navig software remove/update works on Windows only")
        raise typer.Exit(1)


def _remove(
    names: list[str] = typer.Argument(..., help="Program name, full or part (repeatable)."),
    apply: bool = typer.Option(False, "--apply", help="Uninstall (default: preview only)."),
    delete_leftovers: bool = typer.Option(
        False, "--delete-leftovers", help="Move the leftover install folder to the navig trash."
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Uninstall programs silently. A name that fits several programs removes nothing."""
    _need_windows()
    from navig.platform import software

    apps = software.installed_apps()
    picked, problems = [], []
    for name in names:
        found = software.match(apps, name)
        if len(found) == 1:
            picked.append(found[0])
        elif found:
            listed = " | ".join(sorted(a.name for a in found))
            problems.append(f"several programs match '{name}': {listed}")
        else:
            problems.append(f"no program matches '{name}'")
    # One bad name stops the whole run: nothing is removed on a guess.
    if problems or not apply:
        rows = [
            {"name": a.name, "version": a.version, "status": "preview",
             "command": software.uninstall_command(a), "folder": a.install_location}
            for a in picked
        ]
        if json_out:
            typer.echo(json.dumps({"applied": False, "items": rows, "errors": problems}, indent=2))
        else:
            if rows:
                table = ch.Table(box=None, show_header=True, padding=(0, 2))
                table.add_column("Program", no_wrap=True)
                table.add_column("Version", no_wrap=True)
                table.add_column("Uninstall command")
                for row in rows:
                    table.add_row(row["name"], row["version"], row["command"] or "(none)")
                ch.console.print(table)
            for problem in problems:
                ch.error(problem)
            if rows and not problems:
                ch.info("preview only - add --apply to uninstall (machine-wide programs need "
                        "an elevated shell)")
        if problems:
            raise typer.Exit(1)
        return
    results = [software.remove(a, apps, delete_leftovers=delete_leftovers) for a in picked]
    if json_out:
        typer.echo(json.dumps({"applied": True, "items": results, "errors": []}, indent=2))
    else:
        for item in results:
            show = ch.success if item["status"] == "removed" else ch.error
            show(f"{item['name']}: {item['status']} (exit {item['exit_code']})",
                 "; ".join(item["notes"]) or None)
    if any(item["status"] != "removed" for item in results):
        raise typer.Exit(1)


def _update(
    name: str = typer.Argument(None, help="Program to upgrade (omit with --all)."),
    all_apps: bool = typer.Option(False, "--all", help="Upgrade everything winget can."),
    apply: bool = typer.Option(False, "--apply", help="Upgrade (default: only list what is due)."),
) -> None:
    """Upgrade through winget. Without --apply it lists the pending upgrades."""
    _need_windows()
    from navig.platform import software

    if apply and bool(name) == all_apps:
        ch.error("give one program name, or --all")
        raise typer.Exit(1)
    if not shutil.which("winget"):
        ch.error("winget is not installed")
        raise typer.Exit(1)
    if apply:
        command = software.upgrade_command(name)
    else:
        command = ["winget", "upgrade", "--disable-interactivity"]
    code = subprocess.run(command, check=False).returncode
    if not apply:
        planned = subprocess.list2cmdline(software.upgrade_command(name)) if (name or all_apps) else None
        ch.info(f"preview only - add --apply to run: {planned}" if planned
                else "next: navig software update <name> --apply, or --all --apply")
    if code != 0:
        raise typer.Exit(code)


def register(app: typer.Typer) -> None:
    app.command("remove")(_remove)
    app.command("update")(_update)
