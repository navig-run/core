"""`navig setup` — the guided-setup journey from the terminal.

The same record and judgement as the OS / Deck setup screens
(``/api/deck/onboarding``, :mod:`navig.onboarding.journey`): start here, finish on a
phone. Nothing runs without being shown first — ``apply`` and ``first-task`` print
exactly what they will do and ask, unless ``--yes``.

On a computer linked to a Brain elsewhere, setup belongs to that Brain: these commands
say so and change nothing locally, so an install never grows a second, competing
setup record.
"""

from __future__ import annotations

import json

import typer

from navig import console_helper as ch

setup_app = typer.Typer(
    help="Guided setup: purpose, business profile, a recommended plan, and a first real task",
    no_args_is_help=False,
    invoke_without_command=True,
)

_STATUS_STYLE = {
    "done": "[green]● done[/green]",
    "pending": "[yellow]○ to do[/yellow]",
    "attention": "[red]✗ needs attention[/red]",
    "skipped": "[dim]○ skipped[/dim]",
    "unavailable": "[dim]○ not available yet[/dim]",
    "blocked": "[dim]○ waiting[/dim]",
}

_AVAIL_STYLE = {
    "available": "[green]● available now[/green]",
    "requires_connection": "[yellow]○ requires connection[/yellow]",
    "requires_installation": "[yellow]○ requires installation[/yellow]",
    "unavailable": "[red]✗ unavailable[/red]",
}

_NEXT_VERB = {
    "get_started": "navig setup start",
    "choose_language": "navig setup language <en|fr|ru>",
    "choose_purpose": "navig setup purpose <personal|business|infrastructure|join>",
    "describe_business": "navig setup profile --industry …",
    "review_plan": "navig setup plan",
    "apply_plan": "navig setup apply",
    "retry_failed": "navig setup apply --retry-failed",
    "connect_ai": "navig ai providers",
    "reconnect_ai": "navig ai providers",
    "pair_phone": "navig os pair",
    "do_first_task": "navig setup first-task",
    "try_again": "navig setup first-task",
    "link_device": "navig os link",
    "retry": "navig setup status",
    "view_details": "navig doctor",
}


def _fail(msg: str) -> None:
    ch.error(msg)
    raise typer.Exit(1)


def _guard_local() -> None:
    """Refuse on an install linked to a Brain elsewhere — its setup lives there."""
    from navig.onboarding.runner import configured_role  # noqa: PLC0415
    from navig.platform.paths import config_dir  # noqa: PLC0415

    if configured_role(config_dir()) == "node":
        _fail("This computer is linked to your main NAVIG. Continue setup there, "
              "or from the Deck on your phone.")


def _call(fn, *args, **kwargs):  # noqa: ANN001, ANN202
    from navig.core.json_io import JsonReadError  # noqa: PLC0415
    from navig.onboarding.journey import JourneyError  # noqa: PLC0415
    from navig.onboarding.plan import PlanError  # noqa: PLC0415

    try:
        return fn(*args, **kwargs)
    except (JourneyError, PlanError, ValueError) as exc:
        _fail(str(exc))
    except JsonReadError:
        _fail("The setup record could not be read; nothing was changed. Try again in a moment.")
    return None  # unreachable — _fail raises


def _print_status(snap: dict) -> None:
    from navig.console_helper import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Step", no_wrap=True)
    table.add_column("State", no_wrap=True)
    table.add_column("Detail")
    table.add_column("Next step", no_wrap=True)
    for st in snap["stages"]:
        detail = st.get("value") or st["reason"].replace("_", " ")
        nxt = _NEXT_VERB.get(st["action"], "") if st["status"] in ("pending", "attention", "skipped") else ""
        table.add_row(st["id"].replace("_", " "), _STATUS_STYLE.get(st["status"], st["status"]),
                      str(detail), f"[dim]{nxt}[/dim]" if nxt else "")
    ch.console.print(table)
    if snap["ready"]:
        extra = f" (limited: {', '.join(snap['limited'])})" if snap["limited"] else ""
        ch.success(f"Your workspace is ready{extra}.")
    elif snap["next"]:
        row = next(s for s in snap["stages"] if s["id"] == snap["next"])
        ch.info(f"Next: {_NEXT_VERB.get(row['action'], 'navig setup status')}")
    else:
        ch.info("Next: navig setup purpose <personal|business|infrastructure|join>")


@setup_app.callback()
def setup_root(ctx: typer.Context) -> None:
    """Show where setup stands when run without a subcommand."""
    if ctx.invoked_subcommand is None:
        status(json_out=False)


@setup_app.command("status")
def status(json_out: bool = typer.Option(False, "--json", help="Machine-readable output")) -> None:
    """Where setup stands — each step judged from what NAVIG can verify."""
    from navig.onboarding import journey  # noqa: PLC0415

    snap = _call(journey.snapshot)
    if json_out:
        typer.echo(json.dumps(snap, indent=2, default=str))
        return
    _print_status(snap)


@setup_app.command("start")
def start() -> None:
    """Begin guided setup (marks the welcome step)."""
    from navig.onboarding import journey  # noqa: PLC0415

    _guard_local()
    _call(journey.answer, "welcome")
    _print_status(_call(journey.snapshot))


@setup_app.command("language")
def language(code: str = typer.Argument(..., help="en, fr or ru")) -> None:
    """Choose the language setup talks in."""
    from navig.onboarding import journey  # noqa: PLC0415

    _guard_local()
    _call(journey.answer, "language", code.strip().lower())
    ch.success(f"Language: {code}")


@setup_app.command("purpose")
def purpose(value: str = typer.Argument(..., help="personal, business, infrastructure or join")) -> None:
    """How you will use NAVIG. You can add capabilities later without reinstalling."""
    from navig.onboarding import journey  # noqa: PLC0415

    _guard_local()
    _call(journey.answer, "purpose", value.strip().lower())
    _print_status(_call(journey.snapshot))


@setup_app.command("profile")
def profile(
    company: str = typer.Option(None, "--company", help="Company name"),
    industry: str = typer.Option(None, "--industry", help="What the business does, e.g. plumbing"),
    country: str = typer.Option(None, "--country"),
    timezone: str = typer.Option(None, "--timezone", help="e.g. Europe/Paris"),
    team_size: int = typer.Option(None, "--team-size", min=1),
    location: list[str] = typer.Option(None, "--location", help="Repeatable"),
    goal: list[str] = typer.Option(None, "--goal", help="Repeatable: what NAVIG should help with"),
    tool: list[str] = typer.Option(None, "--tool", help="Repeatable: software you already use"),
    describe: str = typer.Option(None, "--describe",
                                 help="Describe the business in your own words; AI proposes the fields"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Save the proposal without asking"),
) -> None:
    """Describe the business. Nothing is required; nothing is invented."""
    from navig.onboarding import journey, templates  # noqa: PLC0415

    _guard_local()
    fields = {"company_name": company, "industry": industry, "country": country,
              "timezone": timezone, "team_size": team_size, "locations": location or None,
              "goals": goal or None, "tools": tool or None}
    proposal = _call(journey.normalize_profile, {k: v for k, v in fields.items() if v is not None})
    if describe:
        from navig.agent import business_profile  # noqa: PLC0415

        try:
            out = business_profile.interpret(describe)
        except business_profile.ProfileUnavailable:
            _fail("No AI connection could read that. Use the options instead, "
                  "e.g. --industry plumbing --team-size 5")
        except ValueError as exc:
            _fail(str(exc))
        merged = dict(out["profile"])
        merged.update(proposal)  # what the owner typed as options wins
        proposal = merged
        if out["dropped"]:
            ch.warning("Left out (not found in your words): " + ", ".join(out["dropped"]))
    if not proposal:
        _fail("Give at least one detail, e.g. --industry plumbing")
    from navig.console_helper import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Field", no_wrap=True)
    table.add_column("Value")
    for k, v in proposal.items():
        table.add_row(k.replace("_", " "), ", ".join(v) if isinstance(v, list) else str(v))
    ch.console.print(table)
    if not yes and not typer.confirm("Save this profile?", default=True):
        ch.info("Nothing saved.")
        return
    _call(journey.answer, "business_profile", proposal)
    suggestion = templates.suggest(proposal.get("industry", ""), proposal.get("goals"))
    ch.success("Business profile saved.")
    if suggestion:
        ch.info(f"Recommended: navig setup plan {suggestion}")
    else:
        ch.info("Next: navig setup templates")


@setup_app.command("templates")
def list_templates(json_out: bool = typer.Option(False, "--json")) -> None:
    """Business templates and how much of each is available on this install."""
    from navig.console_helper import Table  # noqa: PLC0415
    from navig.onboarding import plan  # noqa: PLC0415

    data = _call(plan.list_templates)
    if json_out:
        typer.echo(json.dumps(data, indent=2))
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Template", no_wrap=True)
    table.add_column("Ready now", no_wrap=True)
    table.add_column("What it sets up")
    table.add_column("Next step", no_wrap=True)
    for t in data["templates"]:
        counts = t["counts"]
        total = sum(counts.values())
        table.add_row(t["id"], f"{counts.get('available', 0)}/{total}", t["summary"],
                      f"[dim]navig setup plan {t['id']}[/dim]")
    ch.console.print(table)
    for err in data["errors"]:
        ch.warning(f"Template skipped: {err}")


def _print_plan(p: dict) -> None:
    from navig.console_helper import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Item", no_wrap=True)
    table.add_column("Availability", no_wrap=True)
    table.add_column("Purpose · data it accesses")
    table.add_column("Done", no_wrap=True)
    for i in p["items"]:
        res = (i.get("result") or {}).get("status", "")
        table.add_row(i["id"] + ("" if i["optional"] else " *"),
                      _AVAIL_STYLE.get(i["availability"], i["availability"]),
                      f"{i['purpose']} [dim]· {i['data_access'] or '—'}[/dim]",
                      res)
    ch.console.print(table)
    ch.info("* = part of every setup with this template. Costs: none of these items charge anything.")


@setup_app.command("plan")
def show_plan(
    template: str = typer.Argument(None, help="Template id (default: the one you chose)"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Preview a template on this install, item by item. Runs nothing."""
    from navig.onboarding import journey, plan  # noqa: PLC0415

    tid = template or ((journey.load().get("template") or {}).get("id"))
    if not tid:
        _fail("Which template? See: navig setup templates")
    p = _call(plan.preview, tid)
    if json_out:
        typer.echo(json.dumps(p, indent=2))
        return
    ch.console.print(f"[bold]{p['title']}[/bold] — {p['summary']}")
    _print_plan(p)
    ch.info(f"Next: navig setup apply {tid}")


@setup_app.command("apply")
def apply(
    template: str = typer.Argument(None, help="Template id (default: the one you chose)"),
    only: list[str] = typer.Option(None, "--only", help="Repeatable: apply just these item ids"),
    retry_failed: bool = typer.Option(False, "--retry-failed", help="Run only items that failed last time"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Apply without asking"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Set up the recommended features. Safe to repeat: nothing is duplicated."""
    from navig.onboarding import journey, plan  # noqa: PLC0415

    _guard_local()
    rec = journey.load()
    tid = template or ((rec.get("template") or {}).get("id"))
    if not tid:
        _fail("Which template? See: navig setup templates")
    if (rec.get("template") or {}).get("id") != tid or only:
        items = list(only) if only else None
        _call(journey.answer, "recommendations", {"template": tid, "items": items})
    if not yes and not json_out:
        _print_plan(_call(plan.preview, tid))
        if not typer.confirm("Set up these features?", default=True):
            ch.info("Nothing changed.")
            return
    report = _call(plan.apply, retry_failed_only=retry_failed)
    if json_out:
        typer.echo(json.dumps(report, indent=2))
    else:
        from navig.console_helper import Table  # noqa: PLC0415

        table = Table(box=None, show_header=True, padding=(0, 2))
        table.add_column("Item", no_wrap=True)
        table.add_column("Result", no_wrap=True)
        table.add_column("Note")
        style = {"applied": "[green]● set up[/green]", "kept": "[green]● kept yours[/green]",
                 "connected": "[green]● connected[/green]", "failed": "[red]✗ failed[/red]",
                 "needs_install": "[yellow]○ needs installation[/yellow]",
                 "needs_connection": "[yellow]○ needs connection[/yellow]"}
        for r in report["items"]:
            table.add_row(r["id"], style.get(r["status"], r["status"]), r.get("error") or r.get("note") or "")
        ch.console.print(table)
        if report["failed"]:
            ch.warning("Some items failed. Retry only those: navig setup apply --retry-failed")
        else:
            ch.info("Next: navig setup first-task")
    if report["failed"]:
        raise typer.Exit(1)


@setup_app.command("first-task")
def first_task(
    title: str = typer.Option(None, "--title", help="Your own title instead of the suggested one"),
    yes: bool = typer.Option(False, "--yes", "-y"),
) -> None:
    """Create the first real result for your setup, then prove it exists."""
    from navig.onboarding import journey, plan  # noqa: PLC0415

    _guard_local()
    spec = _call(plan.first_success_spec, journey.load())
    shown = title or spec.get("title")
    what = {"private_reminder": "a private task for tomorrow 09:00",
            "shared_task": "a task for tomorrow 09:00",
            "draft_intervention": "a DRAFT appointment for tomorrow 09:00 (nothing is scheduled until you accept it)",
            "host_health": "a check that your first server is connected"}.get(spec["kind"], spec["kind"])
    ch.info(f"NAVIG will create {what}: “{shown}”")
    if not yes and not typer.confirm("Create it?", default=True):
        ch.info("Nothing created.")
        return
    out = _call(plan.run_first_success, title=title)
    if not out.get("verified"):
        _fail("It was created, but NAVIG could not read it back. Run: navig setup status")
    ch.success(("Created and verified: " if out.get("created") else "Already done: ") + str(out.get("title")))
    snap = journey.snapshot()
    if snap["ready"]:
        ch.success("Your workspace is ready.")


@setup_app.command("finish")
def finish() -> None:
    """Mark setup finished. Refused until every essential step is verified."""
    from navig.onboarding import journey  # noqa: PLC0415

    _guard_local()
    snap = _call(journey.complete)
    ch.success("Setup finished." + (f" Limited: {', '.join(snap['limited'])}." if snap["limited"] else ""))


@setup_app.command("reopen")
def reopen() -> None:
    """Run setup again. Keeps every answer you gave."""
    from navig.onboarding import journey  # noqa: PLC0415

    _guard_local()
    _call(journey.reopen)
    ch.success("Setup reopened.")
