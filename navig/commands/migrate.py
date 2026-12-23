"""
``navig migrate`` — ordered migration pipeline.

Steps
------
config     Migrate Documents\\.navig → ~/.navig config layout
           (wraps tools/migrate_navig_config.py logic)
addons     Migrate legacy addons/ → templates/ architecture
all        Run all steps in dependency order (idempotent)
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import typer

from navig import console_helper as ch
from navig.console_helper import get_console

migrate_app = typer.Typer(
    name="migrate",
    help="Run configuration and data migrations.",
    invoke_without_command=True,
    no_args_is_help=False,
)


@migrate_app.callback()
def _migrate_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        import os as _os  # noqa: PLC0415

        if _os.environ.get("NAVIG_LAUNCHER", "fuzzy") == "legacy":
            print(ctx.get_help())
            raise typer.Exit()
        from navig.cli.launcher import smart_launch  # noqa: PLC0415

        smart_launch("migrate", migrate_app)


# ── Ordered pipeline ─────────────────────────────────────────────────────────

MIGRATION_STEPS: list[tuple[str, str]] = [
    ("config", "Migrate Documents/.navig → ~/.navig layout"),
    ("addons", "Migrate addons/ → templates/ architecture"),
]


def _done_file():
    from navig.config import get_config_manager

    cm = get_config_manager()
    return cm.global_config_dir / ".migrations_done"


def _mark_done(name: str) -> None:
    path = _done_file()
    done = set(path.read_text(encoding="utf-8").splitlines()) if path.exists() else set()
    done.add(name)
    content = "\n".join(sorted(done)) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    _tmp_path: Path | None = None
    try:
        _fd, _tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        _tmp_path = Path(_tmp)
        with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
            _fh.write(content)
        os.replace(_tmp_path, path)
        _tmp_path = None
    finally:
        if _tmp_path is not None:
            _tmp_path.unlink(missing_ok=True)


def _is_done(name: str) -> bool:
    path = _done_file()
    if not path.exists():
        return False
    return name in path.read_text(encoding="utf-8").splitlines()


# ── migrate config ────────────────────────────────────────────────────────────


@migrate_app.command("config")
def migrate_config_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without saving."),
    force: bool = typer.Option(False, "--force", help="Re-run even if already marked complete."),
) -> None:
    """
    Migrate Documents\\.navig → ~/.navig config layout.

    Migrates all configuration files from the legacy Windows
    Documents\\.navig location to the canonical ~/.navig directory.
    Idempotent — safe to re-run.
    """
    step = "config"
    if _is_done(step) and not force:
        ch.success(f"Migration '{step}' already complete (use --force to re-run).")
        return

    # Pull in the logic from tools/migrate_navig_config.py
    try:
        migrate_config = _load_config_helper()
        migrate_config(dry_run=dry_run, force=force)
    except ImportError:
        ch.warning("migrate_navig_config script not found — running built-in fallback.")
        _builtin_config_migration(dry_run=dry_run)

    if not dry_run:
        _mark_done(step)
        ch.success(f"Migration '{step}' complete.")


def _load_config_helper():
    """Return ``migrate_config`` from the source checkout's ``core/tools/migrate_navig_config.py``.

    This used to put ``core/scripts`` on sys.path — a directory that no longer exists — so the
    import always failed and every run took the lightweight fallback. Loaded by file path, not
    by putting ``tools/`` on sys.path, where its ``build.py`` would shadow the ``build`` package.
    Raises ImportError when the helper is absent (an installed wheel ships no ``tools/``).
    """
    import importlib.util

    helper = Path(__file__).parent.parent.parent / "tools" / "migrate_navig_config.py"
    spec = (
        importlib.util.spec_from_file_location("_navig_migrate_config_helper", helper)
        if helper.is_file()
        else None
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"migration helper not found: {helper}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.migrate_config


def _builtin_config_migration(dry_run: bool) -> None:
    """Lightweight built-in fallback if the tools/ helper is absent."""
    import shutil

    from navig.platform.paths import config_dir

    # `legacy_documents_config_dir` was imported from navig.platform.paths, where it does
    # not exist — so this built-in fallback migration crashed with ImportError the moment it
    # ran. The legacy pre-migration location is a frozen historical constant; this mirrors
    # navig.commands.init._legacy_documents_config_dir (Documents/.navig).
    source = Path.home() / "Documents" / ".navig"
    dest = config_dir()

    if not source.exists():
        ch.info(f"Source {source} does not exist — nothing to migrate.")
        return

    ch.info(f"Migrating {source} → {dest}")
    for item in source.rglob("*"):
        rel = item.relative_to(source)
        target = dest / rel
        if dry_run:
            ch.dim(f"  would copy: {rel}")
            continue
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(item, target)
                ch.dim(f"  copied: {rel}")
            else:
                ch.dim(f"  skipped (exists): {rel}")


# ── migrate addons ────────────────────────────────────────────────────────────


@migrate_app.command("addons")
def migrate_addons_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview changes without saving."),
    force: bool = typer.Option(False, "--force", help="Re-run even if already marked complete."),
) -> None:
    """
    Migrate legacy addons/ → templates/ architecture.

    Converts addon.json files to template.yaml format in both the
    repository and per-host user directories.
    """
    step = "addons"
    if _is_done(step) and not force:
        ch.success(f"Migration '{step}' already complete (use --force to re-run).")
        return

    try:
        from navig.migrations.migrate_addons_to_templates import (  # noqa: PLC0415
            AddonToTemplateMigration,
        )

        ok = AddonToTemplateMigration(dry_run=dry_run, force=force).run()
    except Exception as exc:
        ch.error(f"Migration '{step}' failed: {exc}")
        raise typer.Exit(1) from exc

    if not dry_run and ok:
        _mark_done(step)
        ch.success(f"Migration '{step}' complete.")
    elif not ok:
        ch.warning(f"Migration '{step}' finished with errors — not marked complete.")
        raise typer.Exit(1)


# ── migrate all ───────────────────────────────────────────────────────────────


@migrate_app.command("all")
def migrate_all_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview all steps without saving."),
    force: bool = typer.Option(False, "--force", help="Re-run all steps even if already done."),
) -> None:
    """
    Run all migration steps in dependency order.

    Each step is idempotent — already-complete steps are skipped
    unless --force is given.
    """
    ch.heading("NAVIG Migration Pipeline")
    if dry_run:
        ch.warning("DRY RUN — no changes will be saved.")

    errors: list[str] = []
    for name, description in MIGRATION_STEPS:
        ch.info(f"Step: {name} — {description}")
        try:
            # Invoke each step via its Typer command function
            if name == "config":
                migrate_config_cmd(dry_run=dry_run, force=force)
            elif name == "addons":
                migrate_addons_cmd(dry_run=dry_run, force=force)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                ch.error(f"Step '{name}' failed.")
                errors.append(name)

    if errors:
        ch.error(f"Pipeline completed with failures: {', '.join(errors)}")
        raise typer.Exit(1)
    else:
        ch.success("All migration steps complete.")


# ── migrate status ────────────────────────────────────────────────────────────


@migrate_app.command("status")
def migrate_status_cmd() -> None:
    """Show which migration steps have been completed."""
    path = _done_file()
    done = set(path.read_text(encoding="utf-8").splitlines()) if path.exists() else set()

    ch.heading("Migration Status")
    for name, description in MIGRATION_STEPS:
        mark = "[green]✓[/green]" if name in done else "[yellow]○[/yellow]"

        get_console().print(f"  {mark} {name:<16} {description}")
