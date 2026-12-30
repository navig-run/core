import os
import subprocess
import sys
from pathlib import Path

import typer

from navig.lazy_loader import lazy_import
from navig.platform.paths import resolve_user_path

ch = lazy_import("navig.console_helper")

script_app = typer.Typer(
    name="script",
    help="Manage and run automation scripts",
    no_args_is_help=True,
)


def _get_scripts_dir() -> Path:
    # The canonical user-scripts dir (config_dir()/scripts) — the SAME dir ScriptEvolver,
    # navig ahk, and navig mount use, so `navig script` (list/run/edit/new) can never diverge
    # from them again (see #276/#285). Routed through the shared helper so the location has
    # exactly one home.
    from navig.platform.paths import scripts_dir  # noqa: PLC0415

    return scripts_dir()


@script_app.command("list")
def list_scripts():
    """List available scripts."""
    scripts_dir = _get_scripts_dir()
    if not scripts_dir.exists():
        ch.info("No scripts directory found.")
        return

    scripts = list(scripts_dir.glob("*.py"))
    if not scripts:
        ch.info("No scripts found.")
        return

    from rich.table import Table

    table = Table(title="Available Scripts")
    table.add_column("Name", style="cyan")
    table.add_column("Path", style="dim")

    for s in scripts:
        table.add_row(s.stem, str(s))

    ch.console.print(table)


@script_app.command(
    "run",
    # Everything after the name belongs to the script. Without this, the documented
    # `navig script run process_data --input file.csv` answered "No such option: --input".
    context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
def run_script(
    name: str = typer.Argument(..., help="Script name (without extension)"),
    args: list[str] | None = typer.Argument(None, help="Arguments to pass to script"),
):
    """Run a Python script."""
    scripts_dir = _get_scripts_dir()
    script_path = scripts_dir / f"{name}.py"

    if not script_path.exists():
        # Try local path?
        local_path = resolve_user_path(name)
        if local_path.exists() and local_path.suffix == ".py":
            script_path = local_path
        else:
            ch.error(f"Script not found: {name}")
            ch.info("List them with: navig script list")
            raise typer.Exit(2)

    ch.info(f"Running script: {script_path.name}")

    cmd = [sys.executable, str(script_path)]
    if args:
        cmd.extend(args)

    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        # The script IS the command: a failed run must not report success, or
        # `navig script run deploy && <next>` runs the next step on a failed deploy.
        # Exit 1 rather than propagating e.returncode — a signal death is negative and
        # would be remapped by the shell into something meaningless. The real code stays
        # in the message.
        ch.error(f"Script failed with exit code {e.returncode}")
        raise typer.Exit(1) from e
    except Exception as e:
        ch.error(f"Failed to run script: {type(e).__name__}: {e}")
        raise typer.Exit(1) from e


@script_app.command("edit")
def edit_script(
    name: str = typer.Argument(..., help="Script name"),
):
    """Open script in editor."""
    scripts_dir = _get_scripts_dir()
    script_path = scripts_dir / f"{name}.py"

    if not script_path.exists():
        ch.error(f"Script not found: {name}")
        ch.info("List them with: navig script list")
        raise typer.Exit(2)

    editor = os.environ.get("EDITOR", "notepad" if sys.platform == "win32" else "nano")
    from navig.platform.opener import editor_argv  # noqa: PLC0415

    subprocess.run([*editor_argv(editor), str(script_path)])


@script_app.command("new")
def new_script(
    name: str = typer.Argument(..., help="Script name"),
    template: str = typer.Option("basic", "--template", "-t", help="Template to use"),
):
    """Create a new manual script."""
    scripts_dir = _get_scripts_dir()
    scripts_dir.mkdir(parents=True, exist_ok=True)

    script_path = scripts_dir / f"{name}.py"
    if script_path.exists():
        ch.error(f"Script already exists: {name}")
        ch.info(f"Edit it with: navig script edit {name}")
        raise typer.Exit(2)

    content = ""
    if template == "basic":
        content = """#!/usr/bin/env python3
import sys
import os

def main():
    print("Hello from Navig Script!")

if __name__ == "__main__":
    main()
"""
    elif template == "automation":
        content = """#!/usr/bin/env python3
from navig.adapters.automation.ahk import AHKAdapter

def main():
    ahk = AHKAdapter()
    if not ahk.is_available():
        print("AHK not found")
        return

    print("Automating...")
    # Add your automation code here

if __name__ == "__main__":
    main()
"""

    with open(script_path, "w", encoding="utf-8") as f:
        f.write(content)

    ch.success(f"Created script: {script_path}")
    ch.info(f"Edit with: navig script edit {name}")
