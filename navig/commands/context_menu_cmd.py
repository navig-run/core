"""``navig system context-menu`` — navigate and manage Windows context menus.

Thin adapter over :mod:`navig.contextmenu`: this module renders, confirms and
prints; every decision about *what* may change lives in the engine, so the CLI,
the MCP tools and the NAVIG OS page cannot drift apart.

Read-only operations accept ``--json`` and never mutate. Mutating operations
require ``--yes``: the confirmation is the operator's, not the CLI's, and an
unattended caller that forgets it gets an error rather than a registry write.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from navig.console_helper import get_console
from navig.contextmenu import audit as audit_context_menus
from navig.contextmenu.inventory import find_entry
from navig.contextmenu.model import CONTEXT_LABELS, Context, Entry
from navig.contextmenu.policy import (
    BUILTIN_PROFILES,
    DEFAULT_PROFILE,
    Intent,
    Profile,
    load_profile,
    save_custom_profile,
)
from navig.contextmenu.store import Store
from navig.contextmenu.transaction import (
    Refused,
    build_plan,
    history,
)
from navig.contextmenu.transaction import (
    apply as apply_plan,
)
from navig.contextmenu.transaction import (
    rollback as rollback_transaction,
)
from navig.contextmenu.transaction import (
    status as manager_status,
)
from navig.contextmenu.transaction import (
    verify as verify_transaction,
)
from navig.platform.paths import resolve_user_path

context_menu_app = typer.Typer(
    help="Inspect and manage Windows Explorer context-menu commands (reversible).",
    no_args_is_help=True,
)
console = get_console()

PROFILE_OPTION = typer.Option(
    DEFAULT_PROFILE, "--profile", "-p", help=f"Profile id ({', '.join(sorted(BUILTIN_PROFILES))})."
)
CONTEXT_OPTION = typer.Option(
    None,
    "--context",
    "-c",
    help="Only this context: " + ", ".join(c.value for c in Context),
)


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _emit(payload: Any) -> None:
    """Machine output: plain JSON on stdout, no rich markup, no wrapping."""
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False, default=str))


def _context_filter(value: str | None) -> Context | None:
    if not value:
        return None
    try:
        return Context(value)
    except ValueError as exc:
        raise typer.BadParameter(
            f"unknown context '{value}' (choose from {', '.join(c.value for c in Context)})"
        ) from exc


def _entry_contexts(entry: Entry) -> list[str]:
    return list(entry.extra.get("contexts") or [entry.context.value])


def _selected(value: str | None) -> list[Entry]:
    inventory = audit_context_menus()
    context = _context_filter(value)
    if context is None:
        return inventory.entries
    return [
        e
        for e in inventory.entries
        if context.value in _entry_contexts(e) or e.context is context
    ]


def _resolve(selector: str) -> Entry:
    inventory = audit_context_menus()
    try:
        entry = find_entry(inventory.entries, selector)
    except LookupError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if entry is None:
        raise typer.BadParameter(f"no context-menu entry matches '{selector}'")
    return entry


def _resolve_or_none(selector: str) -> Entry | None:
    """An inventory entry by id/label, or ``None`` when the selector is not one.

    `hide`/`unhide` accept both a discovered registration and a catalogue tool id;
    a selector that matches neither is an error, never a silent no-op.
    """
    try:
        entry = find_entry(audit_context_menus().entries, selector)
    except LookupError:
        return None
    return entry


def _catalog_tool(selector: str):
    """A catalogue row by id or a unique part of its label. ``None`` if not a tool."""
    from navig.contextmenu import tool_catalog  # noqa: PLC0415

    row = tool_catalog.get(selector)
    if row is not None:
        return row
    needle = selector.strip().lower()
    if not needle:
        return None
    hits = [
        candidate
        for candidate in tool_catalog.CATALOG
        if needle in candidate.label.lower() or needle == candidate.slug
    ]
    if len(hits) > 1:
        raise typer.BadParameter(
            f"'{selector}' matches {len(hits)} catalogue tools: "
            + ", ".join(candidate.id for candidate in hits)
        )
    return hits[0] if hits else None


def _substitute_target(command: str, target: str) -> str:
    """Put *target* where a registered command has ``%1`` / ``%V``, quoted exactly once.

    A registration usually quotes its placeholder already (``"%1"``); a second pair
    of quotes cancels the first, and a path with a space became several arguments.
    """
    import re  # noqa: PLC0415

    def _fill(match: re.Match[str]) -> str:
        inside = command.count('"', 0, match.start()) % 2 == 1
        return target if inside or not target else f'"{target}"'

    return re.sub(r"%[1V]", _fill, command)


def _apply_tool_edits(tool, edits, *, action: str, yes: bool, json_out: bool) -> None:
    """Journal one catalogue tool's on/off change, or say it was already in place.

    The preference in ``tools.json`` is written last: a refused or failed request
    must not change what the next ``apply`` resolves.
    """
    if not yes:
        raise typer.BadParameter(
            f"{action} of {tool.id} requires explicit confirmation: re-run with --yes "
            "[confirmation_required]"
        )
    if not edits:
        Store().set_tool_enabled(tool.id, enabled=action == "unhide")
        payload = {
            "tool": tool.id,
            "action": action,
            "changed": 0,
            "state": "not-registered",
            "note": "recorded the preference; nothing to remove from the live menu",
        }
        if json_out:
            _emit(payload)
        else:
            console.print(
                f"[yellow]{tool.label}[/yellow] is not in the live menu "
                f"({', '.join(tool.contexts) or 'palette only'}); the preference is recorded."
            )
        return
    from navig.contextmenu.registry import default_backend  # noqa: PLC0415
    from navig.contextmenu.transaction import build_edit_plan  # noqa: PLC0415

    plan = build_edit_plan(
        edits,
        profile=f"tool-{action}:{tool.id}",
        backend=default_backend(),
    )
    _apply_one(plan, yes=yes, json_out=json_out)
    Store().set_tool_enabled(tool.id, enabled=action == "unhide")


def _adhoc(action: str, entry: Entry, label: str = "") -> Profile:
    """A one-intent profile, so a single edit goes through the same planner."""
    return Profile(
        id=f"adhoc-{action}",
        label=f"Ad hoc {action}",
        description="One-off change requested on the command line.",
        intents=[Intent(action, f"id:{entry.id}", label=label, exact=True)],
        builtin=False,
    )


# ─── House-style tables (see CLAUDE.md § CLI output) ─────────────────────────


def _table(title: str) -> Table:
    """A table in NAVIG's house style: no box, headers, two-space padding."""
    table = Table(title=title, box=None, show_header=True, padding=(0, 2))
    return table


_CONTEXT_SHORT = {
    "files": "files",
    "folders": "folders",
    "folder_background": "background",
    "drives": "drives",
    "navigation_pane": "nav-pane",
}


def _state_cell(entry: Entry) -> str:
    """Semantic state, glyph included. Short by design: the detail is in `show`."""
    if not entry.enabled:
        return "[dim]○ hidden[/dim]"
    if entry.functioning is False:
        return "[red]✗ broken[/red]"
    if entry.duplicated_with:
        return "[yellow]● dup[/yellow]"
    return "[green]● active[/green]"


def _render_entries(entries: list[Entry], title: str) -> None:
    """The context table.

    The entry *id* is deliberately not a column: it is up to 75 characters of registry
    path, and making it ``no_wrap`` starves every other column (the first version of this
    table silently dropped the label). The label is what a human scans, the context
    disambiguates duplicated labels, and `show` / `--json` carry the id.
    """
    table = _table(title)
    table.add_column("Command")
    table.add_column("Ctx", no_wrap=True)
    table.add_column("Owner", no_wrap=True, max_width=20, overflow="ellipsis")
    table.add_column("State", no_wrap=True)
    table.add_column("Can", no_wrap=True)
    for entry in entries:
        table.add_row(
            entry.label,
            _CONTEXT_SHORT.get(entry.context.value, entry.context.value),
            entry.owner or "[dim]—[/dim]",
            _state_cell(entry),
            ",".join(c.value for c in entry.capabilities) or "[dim]—[/dim]",
        )
    console.print(table)


def _render_problems(entries: list[Entry], title: str) -> None:
    """Findings, one row per entry; the finding text is the wrapping column."""
    table = _table(title)
    table.add_column("Command", no_wrap=True)
    table.add_column("Finding")
    for entry in entries:
        findings = list(entry.problems)
        if entry.duplicated_with:
            findings.append("duplicate of " + ", ".join(entry.duplicated_with))
        if findings:
            table.add_row(f"{entry.label} [dim]({entry.context.value})[/dim]", "; ".join(findings))
    console.print(table)


# ─── Read-only commands ──────────────────────────────────────────────────────


@context_menu_app.command("audit")
def cmd_audit(
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Discover every registration, including broken and duplicated ones."""
    inventory = audit_context_menus()
    if json_out:
        _emit(inventory.to_dict())
        return
    stats = inventory.stats
    table = _table("Context menu inventory")
    table.add_column("Metric", no_wrap=True)
    table.add_column("Count", no_wrap=True, justify="right")
    table.add_column("Metric", no_wrap=True)
    table.add_column("Count", no_wrap=True, justify="right")
    left = [
        ("entries", stats["total"]),
        ("active", stats["active"]),
        ("hidden", stats["hidden"]),
        ("broken", stats["broken"]),
        ("duplicated", stats["duplicated"]),
    ]
    right = [
        ("NAVIG-owned", stats["navig_owned"]),
        ("machine-wide", stats["machine_wide"]),
        ("packaged extensions", len(inventory.packaged)),
        ("file associations", len(inventory.associations)),
        ("editable", stats["editable"]),
    ]
    for index, (name, count) in enumerate(left):
        other = right[index] if index < len(right) else ("", "")
        table.add_row(name, str(count), other[0], str(other[1]))
    console.print(table)
    problems = [e for e in inventory.entries if e.problems or e.duplicated_with]
    if problems:
        console.print()
        _render_problems(problems, "Needs attention")
    console.print()
    for note in inventory.notes:
        console.print(f"[dim]· {note}[/dim]")
    console.print(
        "[dim]Next: [/dim]navig system context-menu plan --profile developer-optimized "
        "[dim](dry run, nothing written)[/dim]"
    )


@context_menu_app.command("list")
def cmd_list(
    context: str | None = CONTEXT_OPTION,
    broken: bool = typer.Option(False, "--broken", help="Only entries whose target is missing."),
    duplicates: bool = typer.Option(False, "--duplicates", help="Only duplicated entries."),
    navig: bool = typer.Option(False, "--navig", help="Only NAVIG-owned entries."),
    editable: bool = typer.Option(False, "--editable", help="Only entries that can be changed."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """List registrations, optionally filtered."""
    entries = _selected(context)
    if broken:
        entries = [e for e in entries if e.functioning is False]
    if duplicates:
        entries = [e for e in entries if e.duplicated_with]
    if navig:
        entries = [e for e in entries if e.navig_owned]
    if editable:
        entries = [e for e in entries if e.editable]
    if json_out:
        _emit({"count": len(entries), "entries": [e.to_dict() for e in entries]})
        return
    if not entries:
        console.print("[yellow]No matching entries.[/yellow]")
        return
    _render_entries(entries, f"{len(entries)} entry(ies)")


@context_menu_app.command("show")
def cmd_show(
    selector: str = typer.Argument(..., help="Entry id, or a unique part of its label."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Show one registration in full."""
    entry = _resolve(selector)
    if json_out:
        _emit(entry.to_dict())
        return
    table = _table(entry.label)
    table.add_column("Field", no_wrap=True)
    table.add_column("Value")
    for key, value in (
        ("id", entry.id),
        ("context", f"{entry.context.value} ({CONTEXT_LABELS[entry.context]})"),
        ("registry", entry.ref.display),
        ("view", entry.ref.view),
        ("handler", entry.handler.value),
        ("owner", entry.owner or "—"),
        ("executable", entry.exe or "—"),
        ("command", entry.command or "—"),
        ("clsid", entry.clsid or "—"),
        ("enabled", "yes" if entry.enabled else f"no ({entry.disabled_by})"),
        ("functioning", {True: "yes", False: "no — target missing", None: "unknown"}[entry.functioning]),
        ("risk", entry.risk.value),
        ("machine-wide", "yes" if entry.machine_wide else "no"),
        ("elevation needed to change", "yes" if entry.elevation_required else "no"),
        ("capabilities", ", ".join(c.value for c in entry.capabilities) or "read-only"),
        ("duplicated with", ", ".join(entry.duplicated_with) or "—"),
        ("per-user override", entry.shadowed_by or "—"),
    ):
        table.add_row(key, str(value))
    console.print(table)
    if entry.problems:
        console.print("\n[red]Problems[/red]")
        for problem in entry.problems:
            console.print(f"  · {problem}")


@context_menu_app.command("plan")
def cmd_plan(
    profile: str = PROFILE_OPTION,
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
    save: bool = typer.Option(False, "--save", help="Write the plan JSON next to the backups."),
) -> None:
    """Dry run: show exactly what a profile would change, and why."""
    store = Store()
    try:
        plan = build_plan(profile, store=store)
    except KeyError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_out:
        _emit(plan.to_dict())
        return
    console.print(
        f"[bold]Profile[/bold] {plan.profile} · {len(plan.edits)} registry edit(s) · "
        f"{sum(1 for o in plan.operations if o.supported)} operation(s)"
    )
    _render_operations(plan)
    _render_diff(plan)
    for warning in plan.warnings:
        console.print(f"[yellow]! {warning}[/yellow]")
    if save:
        path = store.root / f"plan-{plan.id}.json"
        path.write_text(json.dumps(plan.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        console.print(f"\nPlan written to {path}")


def _render_operations(plan: Any) -> None:
    """What the profile means here: one row per intended change.

    ``Change`` is the only wrapping column — it carries the new label, the reason a
    row was skipped, and the elevation note, because those are prose.
    """
    table = _table("Operations")
    table.add_column("Action", no_wrap=True)
    table.add_column("Entry", no_wrap=True)
    table.add_column("Change")
    for op in plan.operations:
        detail = op.reason if not op.supported else op.note
        if op.elevates:
            # Registering needs no administrator; *launching* this one does. Say so
            # before the menu is built rather than at the first UAC prompt.
            detail = (f"{detail} · " if detail else "") + "asks for administrator when used"
        if op.new_label:
            detail = f"→ [bold]{op.new_label}[/bold]" + (f" · {detail}" if detail else "")
        action = op.kind.value if op.supported else f"[dim]{op.kind.value}[/dim] [red]skipped[/red]"
        table.add_row(action, op.target, detail or "[dim]—[/dim]")
    console.print(table)


def _short_registry(registry: str) -> str:
    """``HKCU\\Software\\Classes\\Directory\\shell\\x::LegacyDisable`` → ``HKCU\\Directory\\shell\\x::…``.

    The ``Software\\Classes`` prefix is on every row of this feature; carrying it costs
    ~18 columns that the diff needs for the values themselves.
    """
    return registry.replace("\\Software\\Classes\\", "\\")


def _short_path(path: str) -> str:
    """``C:\\Users\\x\\AppData\\Local\\Navig\\devtools`` → ``%LOCALAPPDATA%\\Navig\\devtools``.

    Same idea as :func:`_short_registry` for filesystem paths: the home prefix is noise,
    and these rows sit next to registry rows that are already abbreviated.
    """
    text = str(path)
    lower = text.lower()
    for token, value in (
        ("%LOCALAPPDATA%", os.environ.get("LOCALAPPDATA", "")),
        ("%APPDATA%", os.environ.get("APPDATA", "")),
        ("%USERPROFILE%", os.environ.get("USERPROFILE", "")),
    ):
        if value and value.lower() in lower:
            at = lower.index(value.lower())
            return text[:at] + token + text[at + len(value) :]
    return text


def _value_cell(value: object) -> str:
    """A registry value as a diff cell. ``'' → ''`` says nothing; name the states."""
    if value == "":
        return "[dim](empty)[/dim]"
    if isinstance(value, str) and value.startswith("(absent"):
        return "[dim](absent)[/dim]"
    return repr(value)


def _change_cell(before: object, after: object) -> str:
    """One diff row's change, named rather than quoted.

    ``LegacyDisable`` carries no data — its *presence* disables the verb — so a raw
    repr renders the row as ``'' → ''``, which looks like no change at all. Name the
    flag transitions, and keep quoted values for real data.
    """
    absent_before = isinstance(before, str) and before.startswith("(absent")
    if after == "" and before == "":
        # Re-planning an applied profile rewrites a flag that is already set; saying so
        # is more useful than printing two empty strings.
        return "[dim](flag already set)[/dim]"
    if after == "":
        left = "[dim](absent)[/dim]" if absent_before else _value_cell(before)
        return f"{left} [dim]→[/dim] [bold](flag set)[/bold]"
    if before == "":
        return "[dim](flag set)[/dim] [dim]→[/dim] [bold](removed)[/bold]"
    return f"{_value_cell(before)} [dim]→[/dim] [bold]{_value_cell(after)}[/bold]"


def _render_diff(plan: Any) -> None:
    if not plan.edits:
        console.print("[yellow]No registry edits in this plan.[/yellow]")
        return
    table = _table("Before / after")
    table.add_column("Registry value", no_wrap=True)
    table.add_column("Change")
    for row in plan.diff():
        table.add_row(_short_registry(row["registry"]), _change_cell(row["before"], row["after"]))
    console.print(table)


@context_menu_app.command("diff")
def cmd_diff(
    profile: str = PROFILE_OPTION,
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """The before/after diff only (same planner as `plan`)."""
    plan = build_plan(profile, store=Store())
    rows = plan.diff()
    if json_out:
        _emit({"profile": plan.profile, "diff": rows, "warnings": plan.warnings})
        return
    _render_diff(plan)
    for warning in plan.warnings:
        console.print(f"[yellow]! {warning}[/yellow]")


@context_menu_app.command("status")
def cmd_status(
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Backup, rollback and inventory status."""
    store = Store()
    payload = {"manager": manager_status(store=store), "inventory": audit_context_menus().stats}
    if json_out:
        _emit(payload)
        return
    table = _table("Context menu manager")
    table.add_column("Field", no_wrap=True)
    table.add_column("Value")
    table.add_row("data directory", payload["manager"]["data_dir"])
    table.add_row("transactions", str(payload["manager"]["transactions"]))
    table.add_row("snapshots", str(payload["manager"]["snapshots"]))
    table.add_row("recovery scripts", str(payload["manager"]["recovery_scripts"]))
    table.add_row(
        "rollback available",
        "[green]● yes[/green]"
        if payload["manager"]["rollback_available"]
        else "[dim]○ no[/dim]",
    )
    last = payload["manager"]["last_applied"]
    table.add_row(
        "last applied",
        f"{last['id']} [dim]({last.get('status')})[/dim]" if last else "[dim]never[/dim]",
    )
    table.add_row("entries", str(payload["inventory"]["total"]))
    console.print(table)
    console.print(
        "[dim]Next: [/dim]navig system context-menu plan --profile developer-optimized"
    )


@context_menu_app.command("verify")
def cmd_verify(
    transaction: str | None = typer.Option(
        None, "--transaction", "-t", help="Transaction id (default: the latest applied one)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Re-read the registry and check that the change is still in place."""
    from navig.contextmenu.transaction import Transaction

    store = Store()
    payload = store.load_transaction(transaction) if transaction else store.latest_transaction()
    if payload is None:
        raise typer.BadParameter("no transaction to verify")
    result = verify_transaction(Transaction.from_dict(payload))
    if json_out:
        _emit({"transaction": payload["id"], **result})
        return
    if result["ok"]:
        console.print(f"[green]Verified[/green] {payload['id']} — {result['checked']} value(s) match.")
    else:
        console.print(f"[red]Mismatch[/red] in {payload['id']}:")
        for row in result["mismatches"]:
            console.print(f"  · {row['registry']}: expected {row['expected']!r}, found {row['actual']!r}")


@context_menu_app.command("history")
def cmd_history(
    limit: int = typer.Option(20, "--limit", "-n", help="How many transactions to show."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Recorded changes, newest first."""
    records = history(store=Store(), limit=limit)
    if json_out:
        _emit({"count": len(records), "transactions": records})
        return
    table = _table("History")
    table.add_column("id", no_wrap=True)
    table.add_column("created", no_wrap=True)
    table.add_column("profile", no_wrap=True)
    table.add_column("status", no_wrap=True)
    table.add_column("edits", no_wrap=True, justify="right")
    table.add_column("rollback of")
    for record in records:
        status = str(record["status"])
        cell = (
            f"[green]● {status}[/green]"
            if status == "verified"
            else f"[yellow]● {status}[/yellow]"
            if status in ("applied", "rolled_back")
            else f"[red]✗ {status}[/red]"
        )
        table.add_row(
            str(record["id"]),
            str(record["created_at"]),
            str(record["profile"]),
            cell,
            str(record["edits"]),
            str(record.get("rollback_of") or "[dim]—[/dim]"),
        )
    console.print(table)


@context_menu_app.command("profile")
def cmd_profile(
    name: str | None = typer.Argument(None, help="Profile id to show (omit to list)."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """List profiles, or show one profile's policy."""
    store = Store()
    profiles = list(BUILTIN_PROFILES.values()) + store.load_custom_profiles()
    if name is None:
        if json_out:
            _emit({"profiles": [p.to_dict() for p in profiles]})
            return
        table = _table("Profiles")
        table.add_column("id", no_wrap=True)
        table.add_column("label", no_wrap=True)
        table.add_column("built-in", no_wrap=True)
        table.add_column("intents", no_wrap=True, justify="right")
        table.add_column("groups")
        for profile in profiles:
            table.add_row(
                profile.id,
                profile.label,
                "[dim]yes[/dim]" if profile.builtin else "[green]custom[/green]",
                str(len(profile.intents)),
                ", ".join(g.label for g in profile.tools) or "[dim]—[/dim]",
            )
        console.print(table)
        return
    try:
        profile = load_profile(name, store)
    except KeyError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_out:
        _emit(profile.to_dict())
        return
    console.print(f"[bold]{profile.label}[/bold] ({profile.id})\n{profile.description}\n")
    for intent in profile.intents:
        extra = f" → {intent.label}" if intent.label else ""
        console.print(f"  {intent.action:7} {intent.match}{extra}")
        if intent.note:
            console.print(f"          [dim]{intent.note}[/dim]")
    for group in profile.tools:
        console.print(f"\n  [bold]{group.label}[/bold]")
        for item in group.items:
            console.print(f"    · {item.label}")


# ─── Mutating commands ───────────────────────────────────────────────────────


@context_menu_app.command("apply")
def cmd_apply(
    profile: str = typer.Option(
        DEFAULT_PROFILE, "--profile", "-p", help="Profile to apply."
    ),
    plan_file: Path | None = typer.Option(
        None, "--plan", help="Apply a saved plan JSON instead of resolving the profile again."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the change."),
    force: bool = typer.Option(False, "--force", help="Apply even if the plan is stale."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Snapshot, apply and verify a profile (requires --yes)."""
    store = Store()
    try:
        if plan_file:
            payload = json.loads(resolve_user_path(plan_file).read_text(encoding="utf-8"))
            plan = _plan_from_json(payload)
        else:
            plan = build_plan(profile, store=store)
        result = apply_plan(plan, store=store, confirm=yes, force=force)
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    except KeyError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_out:
        _emit(result.to_dict())
        return
    console.print(
        f"[green]{result.status}[/green] {result.transaction.id} — "
        f"{result.applied} edit(s) applied, verified: {'yes' if result.verified else 'no'}"
    )
    if result.failed:
        for failure in result.failed:
            console.print(f"[red]failed[/red] {failure['registry']}: {failure['error']}")
    console.print(f"snapshot: {result.transaction.snapshot}")
    console.print(f"recovery: {result.transaction.recovery_script}")


@context_menu_app.command("install")
def cmd_install(
    profile: str = typer.Option(
        DEFAULT_PROFILE, "--profile", "-p", help="Profile to install."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the change."),
    force: bool = typer.Option(False, "--force", help="Apply even if the plan is stale."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Install the menu policy. The same engine and gate as `apply`, under the name
    people actually use — no administrator, nothing installed per-machine.

    Equivalent to `apply --profile <id>`; kept as its own command so a normal user
    has one obvious verb for "make my context menu NAVIG's".
    """
    cmd_apply(profile=profile, plan_file=None, yes=yes, force=force, json_out=json_out)


def _plan_from_json(payload: dict[str, Any]):
    """Rehydrate a saved plan for ``apply --plan``.

    Only the *edits* are taken from the file: a plan file is a reviewed list of
    value writes, not a script, so there is nothing else it could legitimately
    carry into the registry.
    """
    from navig.contextmenu.model import Edit
    from navig.contextmenu.transaction import Plan

    edits = [Edit.from_dict(item) for item in payload.get("edits") or []]
    return Plan(
        id=str(payload.get("plan_id") or "imported"),
        profile=str(payload.get("profile") or "imported"),
        created_at=str(payload.get("created_at") or ""),
        edits=edits,
        before=dict(payload.get("before") or {}),
    )


@context_menu_app.command("rollback")
def cmd_rollback(
    transaction: str | None = typer.Option(
        None, "--transaction", "-t", help="Transaction id (default: the latest applied one)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the rollback."),
    force: bool = typer.Option(False, "--force", help="Roll back even if the registry drifted."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Restore the values a transaction replaced (requires --yes)."""
    try:
        result = rollback_transaction(
            transaction, store=Store(), force=force, confirm=yes
        )
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    except KeyError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_out:
        _emit(result.to_dict())
        return
    console.print(
        f"[green]{result.transaction.status}[/green] {result.transaction.id} "
        f"(rollback of {result.transaction.rollback_of}) — {result.applied} edit(s), "
        f"verified: {'yes' if result.verified else 'no'}"
    )
    for failure in result.failed:
        console.print(f"[red]failed[/red] {failure['registry']}: {failure['error']}")


@context_menu_app.command("restore-defaults")
def cmd_restore_defaults(
    all_transactions: bool = typer.Option(
        False, "--all", help="Roll back every applied transaction, newest first."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Return managed registrations to the captured originals."""
    store = Store()
    if all_transactions:
        records = [
            r
            for r in store.list_transactions(limit=200)
            if r.get("status") in ("verified", "applied") and not r.get("rollback_of")
        ]
    else:
        latest = store.latest_transaction()
        records = [latest] if latest else []
    if not records:
        console.print("[yellow]Nothing to restore.[/yellow]")
        return
    results = []
    for record in records:
        try:
            results.append(
                rollback_transaction(str(record["id"]), store=store, confirm=yes)
            )
        except Refused as exc:
            results.append(exc)
    if json_out:
        _emit(
            [
                r.to_dict() if hasattr(r, "to_dict") and not isinstance(r, Exception)
                else {"refused": str(r)}
                for r in results
            ]
        )
        return
    for result in results:
        if isinstance(result, Exception):
            console.print(f"[red]refused[/red] {result}")
        else:
            console.print(
                f"[green]{result.transaction.status}[/green] "
                f"{result.transaction.rollback_of} — verified: {'yes' if result.verified else 'no'}"
            )


@context_menu_app.command("hide")
def cmd_hide(
    selector: str = typer.Argument(..., help="Entry id, catalogue tool id, or a unique part of a label."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Hide one command without uninstalling anything.

    A discovered vendor registration is hidden with the per-user `LegacyDisable`
    shadow. A NAVIG-owned catalogue tool is removed from the menu and remembered in
    `tools.json`, so a later `apply` does not put it back.
    """
    entry = _resolve_or_none(selector)
    if entry is not None:
        plan = build_plan(_adhoc("hide", entry), store=Store())
        _apply_one(plan, yes=yes, json_out=json_out)
        return
    tool = _catalog_tool(selector)
    if tool is None:
        raise typer.BadParameter(f"no context-menu entry or catalogue tool matches '{selector}'")
    from navig.contextmenu import toolkit  # noqa: PLC0415

    _apply_tool_edits(
        tool,
        toolkit.catalog_edit(tool.id, enabled=False),
        action="hide",
        yes=yes,
        json_out=json_out,
    )


@context_menu_app.command("unhide")
def cmd_unhide(
    selector: str = typer.Argument(..., help="Entry id, catalogue tool id, or a unique part of a label."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Re-enable a command NAVIG hid (only when the mechanism allows it).

    A catalogue tool is re-registered from the catalogue (probes included), and the
    preference cleared so the next `apply` keeps it.
    """
    entry = _resolve_or_none(selector)
    if entry is not None:
        plan = build_plan(_adhoc("show", entry), store=Store())
        _apply_one(plan, yes=yes, json_out=json_out)
        return
    tool = _catalog_tool(selector)
    if tool is None:
        raise typer.BadParameter(f"no context-menu entry or catalogue tool matches '{selector}'")
    from navig.contextmenu import toolkit  # noqa: PLC0415

    try:
        edits = toolkit.catalog_edit(tool.id, enabled=True)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    _apply_tool_edits(tool, edits, action="unhide", yes=yes, json_out=json_out)


@context_menu_app.command("rename")
def cmd_rename(
    selector: str = typer.Argument(..., help="Entry id, or a unique part of its label."),
    label: str = typer.Option(..., "--label", "-l", help="New display label."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Change only the label; the vendor's command line is untouched."""
    entry = _resolve(selector)
    plan = build_plan(_adhoc("rename", entry, label=label), store=Store())
    _apply_one(plan, yes=yes, json_out=json_out)


def _apply_one(plan: Any, *, yes: bool, json_out: bool) -> None:
    unsupported = [op for op in plan.operations if not op.supported]
    if unsupported and not plan.edits:
        raise typer.BadParameter(
            f"this change is not supported: {unsupported[0].reason or 'unsupported registration'}"
        )
    try:
        result = apply_plan(plan, store=Store(), confirm=yes)
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    if json_out:
        _emit(result.to_dict())
        return
    console.print(
        f"[green]{result.status}[/green] {result.transaction.id} — "
        f"{len(plan.edits)} edit(s), verified: {'yes' if result.verified else 'no'}"
    )
    console.print(f"rollback: navig system context-menu rollback -t {result.transaction.id}")


# ─── Export / import ─────────────────────────────────────────────────────────


@context_menu_app.command("export")
def cmd_export(
    path: Path = typer.Argument(..., help="Where to write the configuration document."),
    profile: str = PROFILE_OPTION,
) -> None:
    """Write a portable configuration document (intents + inventory summary)."""
    store = Store()
    try:
        profile_obj = load_profile(profile, store)
    except KeyError as exc:
        raise typer.BadParameter(str(exc)) from exc
    document = store.export_document(audit_context_menus(), profile_obj)
    path.write_text(json.dumps(document, indent=2, ensure_ascii=False), encoding="utf-8")
    console.print(f"[green]Exported[/green] {path} ({len(document['inventory']['entries'])} entries)")


@context_menu_app.command("import")
def cmd_import(
    path: Path = typer.Argument(..., help="Configuration document to import."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm adding the profile."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Import a profile from another machine as a *custom* profile.

    Never applied automatically: an imported profile is a description of intent, and
    it is resolved against this machine only when the operator applies it.
    """
    from navig.contextmenu.policy import Profile as _Profile

    try:
        document = json.loads(resolve_user_path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise typer.BadParameter(f"cannot read {path}: {exc}") from exc
    if document.get("kind") != "navig-context-menu-config":
        raise typer.BadParameter("not a NAVIG context-menu configuration document")
    if int(document.get("version") or 0) > 1:
        raise typer.BadParameter(
            f"document version {document.get('version')} is newer than this NAVIG understands"
        )
    raw = document.get("profile")
    if not raw:
        raise typer.BadParameter("document carries no profile")
    profile = _Profile(
        id=f"imported-{raw.get('id') or 'custom'}",
        label=f"{raw.get('label') or 'Imported'} (imported)",
        description=str(raw.get("description") or ""),
        intents=[Intent.from_dict(i) for i in raw.get("intents") or []],
        builtin=False,
    )
    payload = {
        "profile": profile.id,
        "intents": len(profile.intents),
        "source_machine": document.get("machine"),
        "source_entries": len((document.get("inventory") or {}).get("entries") or []),
        "this_machine_entries": len(audit_context_menus().entries),
    }
    if yes:
        save_custom_profile(profile, Store())
        payload["saved"] = True
    if json_out:
        _emit(payload)
        return
    console.print(
        f"[green]Imported[/green] {profile.id}: {len(profile.intents)} intent(s) from "
        f"{document.get('machine') or 'unknown machine'}"
        + (" — saved as a custom profile" if yes else " (dry run; pass --yes to save)")
    )
    console.print("Review it with: navig system context-menu profile " + profile.id)


# ─── Tooling: the engine, the legacy menus, one switch, one archive ───────────


@context_menu_app.command("tools")
def cmd_tools(
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Every NAVIG tool in the menu: the devtools engine, the legacy submenus, ours.

    `audit` answers "what does this machine show"; this answers "what does NAVIG put
    there, where does it live, and is any of it broken". The engine and its manifest sit
    in %LOCALAPPDATA%, which is exactly the place nobody looks.
    """
    from navig.contextmenu.registry import default_backend
    from navig.contextmenu.toolkit import overlaps, report

    backend = default_backend()
    result = report(backend)
    dups = overlaps(result.groups, backend)
    if json_out:
        _emit({**result.to_dict(), "overlaps": [list(pair) for pair in dups]})
        return

    table = _table("NAVIG tools")
    table.add_column("Kind", no_wrap=True)
    table.add_column("Name", no_wrap=True)
    table.add_column("Where", style="dim")
    table.add_column("State", no_wrap=True)
    table.add_column("Detail")
    engine_state = (
        "[green]● ok[/green]" if result.engine_state == "ok" else "[red]✗ missing[/red]"
    )
    table.add_row(
        "engine",
        "devtools",
        _short_path(result.devtools_dir),
        engine_state,
        f"{len(result.missing_files)} helper file(s) missing" if result.missing_files else "all files present",
    )
    manifest_state = (
        "[green]● ok[/green]" if result.manifest_state == "ok" else "[red]✗ missing[/red]"
    )
    table.add_row("manifest", "menu.manifest.json", _short_path(result.devtools_dir), manifest_state, "")
    for group in result.groups:
        table.add_row(
            "legacy menu",
            group.label,
            _short_registry(group.key),
            "[green]● installed[/green]" if group.installed else "[dim]○ —[/dim]",
            f"{len(group.items)} item(s) in {', '.join(group.installed_in) or 'no class'}",
        )
    submenu = (
        "[yellow]○ hidden[/yellow]"
        if result.submenu_disabled
        else ("[green]● shown[/green]" if result.submenu_state == "ok" else "[dim]○ —[/dim]")
    )
    table.add_row(
        "managed",
        "NAVIG Tools",
        f"{result.managed_items} item(s)",
        submenu,
        f"{result.managed_contexts} context(s)",
    )
    table.add_row(
        "shell menu",
        "classic" if result.classic_menu else "Windows 11 modern",
        "",
        "[green]● synchronous[/green]" if result.classic_menu else "[yellow]○ async[/yellow]",
        "no 'Loading...' rows" if result.classic_menu else "async rows: menu opens tall, then collapses",
    )
    console.print(table)

    if result.catalog:
        counts: dict[str, dict[str, int]] = {}
        for row in result.catalog:
            bucket = counts.setdefault(
                str(row["category_label"]), {"total": 0, "shown": 0, "off": 0, "missing": 0}
            )
            bucket["total"] += 1
            if row["state"] in ("shown", "partial"):
                bucket["shown"] += 1
            elif row["state"] == "missing-program":
                bucket["missing"] += 1
            elif row["state"] in ("off", "opt-in"):
                bucket["off"] += 1
        console.print()
        catalogue_table = _table(f"Catalogue (v{result.catalog_version})")
        catalogue_table.add_column("Category", no_wrap=True)
        catalogue_table.add_column("Tools", justify="right", no_wrap=True)
        catalogue_table.add_column("In menu", justify="right", no_wrap=True)
        catalogue_table.add_column("Off / opt-in", justify="right", no_wrap=True)
        catalogue_table.add_column("Missing program", justify="right", no_wrap=True)
        for label, bucket in counts.items():
            catalogue_table.add_row(
                label,
                str(bucket["total"]),
                str(bucket["shown"]),
                str(bucket["off"]),
                str(bucket["missing"]),
            )
        console.print(catalogue_table)
        console.print(
            f"[dim]launcher: {result.launcher} · palette-only rows are surfaced by "
            "Anchor, not the menu; `tools --json` carries every row and its state.[/dim]"
        )

    if dups:
        console.print()
        console.print("[yellow]Same command in two menus[/yellow] — the legacy one is the duplicate:")
        for legacy, managed in dups:
            console.print(f"  · {legacy}  →  already in NAVIG Tools as {managed}")
    if result.missing_files:
        console.print()
        console.print(f"[red]Missing[/red] {', '.join(result.missing_files)} in {result.devtools_dir}")
        console.print("Re-run the devtools installer to restore them, then `tools` again.")
    console.print()
    console.print(
        f"archive: {len(list(Path(result.legacy_dir).glob('*/archive.json')))} copy set(s) in "
        f"{_short_path(result.legacy_dir)}"
    )
    console.print(
        "[dim]Next: `navig system context-menu disable` hides both NAVIG submenus "
        "(reversible); `migrate --copy` keeps a copy of the engine and manifest in NAVIG's "
        "own data dir.[/dim]"
    )


@context_menu_app.command("exec")
def cmd_exec(
    tool: str = typer.Argument(..., help="Catalogue tool id, or a unique part of its label."),
    target: str = typer.Option("", "--target", "-t", help="File or folder the tool acts on."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print the command the menu would run; run nothing."
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Run one catalogue tool exactly as its menu entry would.

    Anchor's palette and the right-click menu therefore share one execution path:
    the same placeholder, the same program probe, the same command line. A tool that
    takes a selection refuses to run without one, rather than guessing at a target.
    """
    import subprocess

    from navig.contextmenu import toolkit  # noqa: PLC0415
    from navig.contextmenu.policy import fill_target  # noqa: PLC0415
    from navig.contextmenu.registry import expand_env  # noqa: PLC0415

    row = _catalog_tool(tool)
    if row is None:
        raise typer.BadParameter(f"no catalogue tool matches '{tool}'")
    # A background-only tool (Copy IP, Reduce Memory) acts on nothing selected: it must
    # not demand --target just because it has a shell context.
    needs_target = "{TARGET}" in row.command or bool(row.reuse)
    if row.palette_only and target:
        raise typer.BadParameter(f"{row.label} takes no target")
    if needs_target and not target:
        raise typer.BadParameter(
            f"{row.label} needs --target (it acts on a file or folder)"
        )

    resolved = None
    if target:
        resolved = resolve_user_path(target)
        if not resolved.exists():
            raise typer.BadParameter(f"no such file or folder: {target}")

    command = row.command
    if "{TARGET}" in command:
        if resolved is None:  # pragma: no cover - guarded above
            raise typer.BadParameter(f"{row.label} needs --target")
        context = Context.FOLDERS if resolved.is_dir() else Context.FILES
        command = fill_target(command, context)
        command = command.replace("%1", str(resolved)).replace("%V", str(resolved))
    if row.reuse:
        from navig.contextmenu.policy import _find_reuse  # noqa: PLC0415

        inventory = audit_context_menus()
        source = _find_reuse(inventory, row.reuse, Context.FOLDERS) or _find_reuse(
            inventory, row.reuse, Context.FILES
        )
        if source is None or not source.command:
            raise typer.BadParameter(
                f"no existing registration to reuse for {row.label} ({row.reuse})"
            )
        command = _substitute_target(source.command, "" if resolved is None else str(resolved))
    if "{NAVIG}" in command:
        command = command.replace("{NAVIG}", toolkit.navig_launcher())
    command = expand_env(command)

    if dry_run:
        payload = {"tool": row.id, "label": row.label, "command": command, "dry_run": True}
        if json_out:
            _emit(payload)
        else:
            console.print(payload["command"])
        return

    from navig.core.proc_text import decode_console_result  # noqa: PLC0415
    from navig.platform.process import CREATE_NO_WINDOW  # noqa: PLC0415 — 0 off Windows

    try:
        # A catalogue tool is an arbitrary program, so no single codec is right for its
        # output: capture bytes and let decode_console_result read UTF-8 or the console
        # page, whichever the child actually wrote.
        completed = decode_console_result(subprocess.run(
            command,
            shell=False,
            capture_output=True,
            timeout=600,
            creationflags=CREATE_NO_WINDOW,
        ))
    except subprocess.TimeoutExpired as exc:
        raise typer.BadParameter(f"{row.label} did not finish within 10 minutes") from exc
    payload = {
        "tool": row.id,
        "label": row.label,
        "command": command,
        "exit_code": completed.returncode,
        "stdout": (completed.stdout or "")[-8000:],
        "stderr": (completed.stderr or "")[-8000:],
    }
    if json_out:
        _emit(payload)
    else:
        if payload["stdout"]:
            console.print(payload["stdout"])
        if payload["stderr"]:
            console.print(f"[red]{payload['stderr']}[/red]")
    if completed.returncode:
        raise typer.Exit(code=completed.returncode)


@context_menu_app.command("classic")
def cmd_classic(
    off: bool = typer.Option(False, "--off", help="Restore the Windows 11 modern menu."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the change."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Switch to the classic Windows context menu (reversible).

    The Windows 11 menu is asynchronous: every shell extension that has not answered yet
    is drawn as a "Loading..." row, so the menu opens sized for all pending handlers and
    collapses item by item. That is a shell behaviour, not a NAVIG item. The classic menu
    is synchronous — no placeholder rows — and it is the surface NAVIG's generated
    Tools/Actions menus and per-file-type categories render in full.
    """
    from navig.contextmenu.registry import default_backend  # noqa: PLC0415
    from navig.contextmenu.toolkit import (  # noqa: PLC0415
        classic_menu_edits,
        classic_menu_enabled,
    )
    from navig.contextmenu.transaction import build_edit_plan  # noqa: PLC0415

    backend = default_backend()
    enabled = not off
    if classic_menu_enabled(backend) == enabled:
        payload = {"changed": 0, "classic": enabled, "state": "classic" if enabled else "modern"}
        if json_out:
            _emit(payload)
        else:
            console.print(
                f"[green]Already using the {'classic' if enabled else 'Windows 11'} menu[/green] "
                "— nothing to write."
            )
        return
    edits = classic_menu_edits(enabled=enabled, backend=backend)
    plan = build_edit_plan(
        edits, profile=f"classic-menu-{'on' if enabled else 'off'}", backend=backend
    )
    if json_out and not yes:
        _emit({"plan": plan.to_dict(include_before=False)})
        return
    if not yes:
        console.print(
            ("Switch to the classic context menu" if enabled else "Restore the Windows 11 menu")
            + f" ({len(plan.edits)} value(s))."
        )
        console.print("[dim]Dry run — pass --yes to apply. Restart Explorer afterwards.[/dim]")
        return
    try:
        result = apply_plan(plan, store=Store(), confirm=yes)
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    if json_out:
        _emit({**result.to_dict(), "classic": enabled, "restart_explorer": True})
        return
    console.print(
        f"[green]{result.status}[/green] {result.transaction.id} — "
        f"verified: {'yes' if result.verified else 'no'}"
    )
    console.print(
        "Restart Explorer for it to take effect: "
        "[dim]Stop-Process -Name explorer[/dim] (Windows restarts it automatically)."
    )
    console.print(f"[dim]Undo: navig system context-menu rollback -t {result.transaction.id} --yes[/dim]")


@context_menu_app.command("enable")
def cmd_enable(
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the change."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Show the NAVIG Tools submenu — the one switch, and it only removes a flag."""
    _switch_submenu(enabled=True, yes=yes, json_out=json_out)


@context_menu_app.command("disable")
def cmd_disable(
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the change."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Hide the NAVIG Tools submenu without unregistering anything.

    Writes `LegacyDisable` on the submenu root, so the items stay registered and one
    `enable` brings them back; nothing is deleted and no file is touched.
    """
    _switch_submenu(enabled=False, yes=yes, json_out=json_out)


def _switch_submenu(*, enabled: bool, yes: bool, json_out: bool) -> None:
    from navig.contextmenu.registry import default_backend
    from navig.contextmenu.toolkit import switch_edits
    from navig.contextmenu.transaction import build_edit_plan

    backend = default_backend()
    edits = switch_edits(enabled=enabled, backend=backend)
    if not edits:
        state = "shown" if enabled else "hidden"
        if json_out:
            _emit({"changed": 0, "state": state})
            return
        console.print(f"[green]Already {state}[/green] — nothing to write.")
        return
    plan = build_edit_plan(edits, profile=f"submenu-{'enable' if enabled else 'disable'}", backend=backend)
    if json_out and not yes:
        _emit({"plan": plan.to_dict(include_before=False)})
        return
    if not json_out:
        console.print(
            f"Will write {len(plan.edits)} value(s): "
            + ("remove LegacyDisable from" if enabled else "add LegacyDisable to")
            + f" {len(edits)} NAVIG Tools root(s)."
        )
    if not yes:
        console.print("[dim]Dry run — pass --yes to apply. No key is deleted either way.[/dim]")
        return
    try:
        result = apply_plan(plan, store=Store(), confirm=yes)
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    if json_out:
        _emit(result.to_dict())
        return
    console.print(
        f"[green]{result.status}[/green] {result.transaction.id} — {result.applied} value(s), "
        f"verified: {'yes' if result.verified else 'no'}"
    )
    console.print(f"[dim]Undo: navig system context-menu rollback -t {result.transaction.id} --yes[/dim]")


@context_menu_app.command("migrate")
def cmd_migrate(
    copy: bool = typer.Option(
        False, "--copy", help="Write the archive (default: report only, nothing written)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Copy the devtools deployment into NAVIG's own data directory.

    The engine and its manifest live in %LOCALAPPDATA%, outside every NAVIG backup — so a
    profile reset or a wiped AppData loses the only description of four menus. This keeps
    a copy (with a SHA-256 per file) under `~/.navig/contextmenu/legacy/`. It reads the
    deployment and writes only inside NAVIG's data dir: nothing is moved or deleted, and
    the live engine keeps working.
    """
    from navig.contextmenu.toolkit import archive_legacy

    result = archive_legacy(store=Store(), dry_run=not copy)
    if json_out:
        _emit(result)
        return
    if not result["files"]:
        console.print(f"[yellow]Nothing to archive[/yellow] — no devtools files in {result['source']}.")
        return
    table = _table("Devtools archive" + (" (dry run)" if not copy else ""))
    table.add_column("File", no_wrap=True)
    table.add_column("Size", justify="right", no_wrap=True)
    table.add_column("SHA-256", style="dim")
    for item in result["files"]:
        table.add_row(item["name"], f"{item['bytes']:,}", item["sha256"][:16])
    console.print(table)
    if copy:
        console.print(f"[green]Archived[/green] {result['copied']} file(s) → {_short_path(result['target'])}")
    else:
        console.print("[dim]Dry run — pass --copy to write the archive. Nothing outside NAVIG's data dir is touched.[/dim]")
    if result["skipped"]:
        console.print(f"[dim]not present, skipped: {', '.join(result['skipped'])}[/dim]")


@context_menu_app.command("prune")
def cmd_prune(
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the deletion."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Remove submenu items the current profile no longer declares.

    Switching templates has to be able to *shrink* the menu, not only grow it. Only
    NAVIG's own shape is touched (an item key holding a `command` subkey and nothing
    else); anything a user put under NAVIG Tools by hand is left alone. Each deletion is
    journaled, so `rollback` recreates the key and its command.
    """
    from navig.contextmenu.registry import default_backend
    from navig.contextmenu.toolkit import prune_edits
    from navig.contextmenu.transaction import build_edit_plan

    backend = default_backend()
    edits = prune_edits(backend)
    if not edits:
        if json_out:
            _emit({"pruned": 0})
            return
        console.print("[green]Nothing to prune[/green] — the submenu matches the profile.")
        return
    plan = build_edit_plan(edits, profile="prune", backend=backend)
    if json_out and not yes:
        _emit({"pruned": 0, "would_remove": plan.to_dict(include_before=False)})
        return
    names = sorted({edit.ref.path.rsplit("\\", 1)[-1] for edit in edits if not edit.ref.path.endswith("command")})
    if not yes:
        console.print(f"Would remove {len(names)} item(s): {', '.join(names)}")
        console.print("[dim]Dry run — pass --yes to delete. rollback restores them.[/dim]")
        return
    try:
        result = apply_plan(plan, store=Store(), confirm=yes)
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    if json_out:
        _emit(result.to_dict())
        return
    console.print(
        f"[green]{result.status}[/green] {result.transaction.id} — {result.applied} key(s) removed, "
        f"verified: {'yes' if result.verified else 'no'}"
    )
    console.print(f"[dim]Undo: navig system context-menu rollback -t {result.transaction.id} --yes[/dim]")

# ─── Category menus: the right tools for the file you clicked ────────────────


@context_menu_app.command("categories")
def cmd_categories(
    install: bool = typer.Option(
        False, "--install", help="Register the category submenus (one per extension)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Confirm the change."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Per-file-type menus: audio tools for audio, image tools for images.

    Each category registers its own `Navig<Category>` submenu under
    `SystemFileAssociations\\<extension>`, so the shell itself decides when it appears —
    no COM handler, no dynamic menu. A tool whose program is missing is not registered,
    and a category with no runnable tool is not registered at all, so the menu never
    offers a command that cannot run.
    """
    from navig.contextmenu.categories import (
        CATEGORIES,
        available_tools,
        category_plan,
        ensure_scripts,
    )

    store = Store()
    rows = [(category, available_tools(category)) for category in CATEGORIES]
    if json_out and not install:
        _emit(
            {
                "categories": [
                    {
                        "key": category.key,
                        "label": category.label,
                        "extensions": list(category.extensions),
                        "tools": [
                            {"key": tool.key, "label": tool.label, "requires": list(tool.requires)}
                            for tool in tools
                        ],
                        "scripts": sorted(
                            {tool.script for tool in tools if tool.script}
                            | ({category.script} if category.script else set())
                        ),
                    }
                    for category, tools in rows
                ]
            }
        )
        return
    if not json_out:
        table = _table("Category menus")
        table.add_column("Category", no_wrap=True)
        table.add_column("Extensions", no_wrap=False)
        table.add_column("Tools", justify="right", no_wrap=True)
        table.add_column("Available", no_wrap=False)
        for category, tools in rows:
            table.add_row(
                category.label,
                ", ".join(category.extensions),
                str(len(category.tools)),
                ", ".join(tool.label for tool in tools) or "[red]none — programs missing[/red]",
            )
        console.print(table)

    plan = category_plan(store=store)
    if not plan.edits:
        if json_out:
            _emit({"changed": 0})
            return
        console.print("[yellow]Nothing to register[/yellow] — no category tool's program is installed.")
        return
    written = ensure_scripts(store) if install else []
    if not json_out:
        extensions = {edit.ref.path.split("\\shell", 1)[0] for edit in plan.edits}
        console.print(
            f"{len(plan.edits)} value(s) across {len(extensions)} extension(s)"
            + (f"; wrote {len(written)} helper script(s)" if written else "")
        )
    if not install:
        if json_out:
            _emit({"plan": plan.to_dict(include_before=False)})
            return
        console.print("[dim]Dry run — pass --install --yes to register the category menus.[/dim]")
        return
    if not yes:
        console.print("[dim]--install needs --yes.[/dim]")
        return
    try:
        result = apply_plan(plan, store=store, confirm=yes)
    except Refused as exc:
        raise typer.BadParameter(f"{exc} [{exc.code}]") from exc
    if json_out:
        _emit(result.to_dict())
        return
    console.print(
        f"[green]{result.status}[/green] {result.transaction.id} — {result.applied} value(s), "
        f"verified: {'yes' if result.verified else 'no'}"
    )
    console.print(f"[dim]Undo: navig system context-menu rollback -t {result.transaction.id} --yes[/dim]")