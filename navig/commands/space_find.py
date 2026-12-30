"""``navig space search`` and ``navig space sync`` — one body of knowledge on every machine."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from navig import console_helper as ch
from navig.console_helper import Table


def space_search(
    query: list[str] = typer.Argument(..., help="Words to look for, in any language."),
    space: str | None = typer.Option(None, "--space", "-s", help="Search one space only (its id)."),
    projects: bool = typer.Option(False, "--projects", help="Also search registered code projects."),
    limit: int = typer.Option(10, "--limit", "-n", min=1, max=100, help="Most results to show."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable report."),
) -> None:
    """Search the documents of every space at once, from anywhere."""
    from navig.spaces.search import own_spaces, search_spaces  # noqa: PLC0415

    known = own_spaces(projects=projects or space is not None, disabled=space is not None)
    if space is not None and space not in known:
        ch.error(f"no such space: {space} — see: navig space list")
        raise typer.Exit(1)
    text = " ".join(query)
    found = search_spaces(text, limit=limit, spaces={space: known[space]} if space is not None else known)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "query": text,
                    "files_read": found.files_read,
                    "complete": found.complete,
                    "unavailable": found.unavailable,
                    "results": [
                        {"space": h.space, "file": h.rel, "line": h.line, "path": str(h.path), "title": h.title,
                         "snippet": h.snippet}
                        for h in found.hits
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if found.hits:
        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Space", no_wrap=True)
        table.add_column("File", overflow="fold", ratio=2)
        table.add_column("Match", ratio=3)
        from rich.markup import escape  # noqa: PLC0415

        for hit in found.hits:
            table.add_row(hit.space, escape(f"{hit.rel}:{hit.line}"), escape(hit.snippet[:160]))
        ch.console.print(table)
    else:
        ch.info(f"nothing found in {found.files_read} files")
    if found.unavailable:
        ch.warning(f"not searched, the folder is not there: {', '.join(found.unavailable)}")
    elif not found.complete:
        ch.warning("some files are not indexed yet — run the search again to continue")


def space_sync(
    space: str = typer.Argument(..., help="Space to sync (id, name or path)."),
    host: str | None = typer.Option(None, "--host", help="SSH destination of the main copy. Remembered per space."),
    remote_path: str | None = typer.Option(
        None, "--remote-path", help="Folder on the host (default: ~/.navig/spaces/<folder name>)."
    ),
    prefer: str | None = typer.Option(
        None, "--prefer", help="Who wins when both sides changed a file: host, local or newest."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would change; change nothing."),
    allow_deletes: bool = typer.Option(False, "--allow-deletes", help="Accept an unusually large batch of deletions."),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable report."),
) -> None:
    """Sync a space both ways with the machine that owns it (over SSH).

    When both sides changed a file, habits.csv and metrics.csv merge row by row and the host
    wins for the rest. Replaced and deleted versions are kept in .backup/sync/. Databases,
    logs, caches, .dev/ and .local/ stay on their own machine.
    """
    from navig.commands.space import _relation_space_dir  # noqa: PLC0415
    from navig.platform import paths  # noqa: PLC0415
    from navig.spaces import sync as engine  # noqa: PLC0415
    from navig.spaces.space_manifest import load_space_manifest  # noqa: PLC0415

    if prefer is not None and prefer not in engine.PREFER:
        ch.error("--prefer takes host, local or newest")
        raise typer.Exit(2)
    root = Path(_relation_space_dir(space, what="sync")).resolve()
    own_id = load_space_manifest(root).resolved_id or root.name
    folder = paths.data_dir() / "space-sync"
    settings_file = folder / f"{own_id}.json"
    try:
        saved = json.loads(settings_file.read_text(encoding="utf-8")) if settings_file.exists() else {}
    except (OSError, ValueError) as exc:
        ch.error(f"cannot read {settings_file}: {exc}")
        raise typer.Exit(1) from exc
    host = host or saved.get("host")
    if not host:
        ch.error(f"which machine owns this space? navig space sync {own_id} --host <ssh name>")
        raise typer.Exit(2)
    same_host = host == saved.get("host")
    remote_path = remote_path or (saved.get("path") if same_host else None) or f"~/.navig/spaces/{root.name}"
    label = "".join(c if c.isalnum() or c in "-." else "_" for c in host)
    try:
        end = engine.HostEnd.over_ssh(host, remote_path)
        result = engine.sync(
            root, end, folder / f"{own_id}@{label}.base.json", prefer=prefer, dry_run=dry_run,
            allow_deletes=allow_deletes,
        )
    except (engine.SyncError, OSError, RuntimeError) as exc:
        if as_json:
            typer.echo(json.dumps({"space": own_id, "host": host, "ok": False, "error": str(exc)}))
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc
    if not dry_run and (saved.get("host"), saved.get("path")) != (host, remote_path):
        from navig.core.yaml_io import atomic_write_text  # noqa: PLC0415

        atomic_write_text(settings_file, json.dumps({"host": host, "path": remote_path}), encoding="utf-8")

    plan = result.plan
    rows = {
        "sent": plan.push, "received": plan.pull, "merged": plan.merge, "removed_here": plan.retire_local,
        "removed_on_host": plan.retire_host, "conflicts": plan.conflicts, "undecided": plan.unresolved,
        "refused": result.refused, "skipped": plan.skipped,
    }
    if as_json:
        typer.echo(
            json.dumps({"space": own_id, "host": host, "ok": result.clean, "applied": result.applied, **rows},
                       ensure_ascii=False, indent=2)
        )
    elif not any(rows.values()):
        ch.success(f"{own_id} is the same here and on {host}")
    else:
        from rich.markup import escape  # noqa: PLC0415

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Would be" if dry_run else "Result", no_wrap=True)
        table.add_column("Files", no_wrap=True, justify="right")
        table.add_column("")
        for name, files in rows.items():
            if files:
                more = f" … +{len(files) - 4}" if len(files) > 4 else ""
                table.add_row(name.replace("_", " "), str(len(files)), escape(", ".join(files[:4]) + more))
        ch.console.print(table)
        if plan.conflicts and result.applied:
            ch.info(f"replaced versions are in .backup/sync/{result.stamp}/")
        if plan.unresolved:
            ch.warning(f"these differ and neither side was chosen — navig space sync {own_id} --prefer newest")
        if result.refused:
            ch.warning("refused files changed during the sync or could not be written — run it again")
    if not result.clean:
        raise typer.Exit(1)
