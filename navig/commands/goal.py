"""
navig goal — standing goals: tell NAVIG an objective once, it keeps working it.

  navig goal add "Keep backups under 80% of the disk" --every 6h
  navig goal list
  navig goal show <id>
  navig goal run <id>        # one cycle now
  navig goal history <id>    # every cycle still on record
  navig goal pause <id> / resume <id> / remove <id>
  navig goal grant <id> workspace   # let its cycles write notes, wiki pages and tasks

Each cycle is one mission, run unattended under the goal's grant (read-only unless you
widen it: ``workspace`` adds notes, wiki pages and tasks, never files or commands), that ends with a
device-signed receipt and a progress note on Telegram. The goal stops by itself when
the agent reports it done, when it reaches ``--max-cycles``, or after three failed
cycles in a row; it pauses itself when the agent reports it is only waiting on you.
Engine: ``navig.missions.standing_goals``.

Not to be confused with ``navig agent goal`` (the standalone agent's task planner),
which decomposes a request into subtasks once; a standing goal is re-worked on a
schedule until it is met.
"""

from __future__ import annotations

import re
from typing import Any

import typer

from navig import console_helper as ch

goal_app = typer.Typer(
    name="goal",
    help="Standing goals — an objective NAVIG keeps working on a schedule until it is done",
    no_args_is_help=True,
)

_SHORT_EVERY = re.compile(r"^\s*(\d+)\s*(m|min|mins|h|hr|hrs|d)\s*$", re.IGNORECASE)
_UNIT = {"m": "minutes", "min": "minutes", "mins": "minutes", "h": "hours", "hr": "hours",
         "hrs": "hours", "d": "days"}
_STATE_STYLE = {
    "active": "[green]● active[/green]",
    "paused": "[yellow]‖ paused[/yellow]",
    "done": "[cyan]✓ done[/cyan]",
    "stopped": "[red]■ stopped[/red]",
}


def _normalize_every(raw: str) -> str:
    """``6h`` → ``every 6 hours``; anything else (``every 30 minutes``, ``daily at 9am``,
    a cron expression) is passed through for the scheduler's own parser to judge."""
    m = _SHORT_EVERY.match(raw or "")
    if m:
        return f"every {int(m.group(1))} {_UNIT[m.group(2).lower()]}"
    return (raw or "").strip()


def _store():
    from navig.store.board import get_board_store

    return get_board_store()


#: Help for every argument that names a goal.
_GOAL_REF = "The goal: a word from its name, or its id."


def _brain_client() -> Any:
    """This machine's link to its Brain, or None when it is not linked (or is the Brain)."""
    try:
        from navig.brain.client import client_for_state
        from navig.brain.link import read_brain_link_state

        return client_for_state(read_brain_link_state())
    except Exception:  # noqa: BLE001 — an unreadable link is "not linked", never a crash
        return None


def _brain_goals(*, include_finished: bool = True) -> list[dict[str, Any]] | None:
    """The Brain's goals in the shape the commands read, or None when there is no Brain.

    A linked machine runs no goals of its own: they run where the Brain is. Reading
    its local store said "no standing goals" to an operator who has three — or showed
    stale copies from before the machine was linked.
    """
    client = _brain_client()
    if client is None:
        return None
    from navig.brain.client import BrainUnavailable

    try:
        rows = client.standing_goals(include_finished=include_finished)
    except BrainUnavailable as exc:
        ch.error(f"your goals are on the Brain, and it did not answer: {exc}")
        raise typer.Exit(1) from exc
    return [{**row, "run_state": row.get("state"), "_brain": True} for row in rows]


def _resolve(goal_ref: str, *, brain: bool = False) -> dict[str, Any]:
    """A standing goal by a word from its name, its id or the start of its id; exits 1 otherwise.

    On a machine linked to a Brain a name means the Brain's goal: with ``brain=True`` it
    comes back marked ``_brain`` and the caller acts on it over the link, otherwise the
    command says it works where the goal runs. A goal stored on this machine is reached
    by its full id, or by a name nothing on the Brain matches.
    """
    from navig.missions.standing_goals import NO_GOAL_MATCHES, find_goal

    local = _store().list_pursuits()
    ref = str(goal_ref or "").strip()
    # A full id names exactly one goal wherever it is stored, so it is never redirected.
    by_id = next((g for g in local if str(g.get("id")) == ref), None)
    if by_id is not None:
        return by_id
    remote = _brain_goals()
    if remote is not None:
        # This machine is linked to a Brain: goals run THERE. A name is looked up on the
        # Brain first — a machine that was once its own Brain can still hold copies of the
        # same goals that never run, and "master" naming one of those sent an answer to a
        # goal nothing would ever read.
        found, remote_why = find_goal(goal_ref, remote)
        if found is not None and brain:
            return found
        if found is not None:
            ch.error(
                f"'{found.get('title')}' runs on your Brain, and this command works where the goal runs",
                "from here you can: navig goal list | show | answer | resume | pause | done | run | history",
            )
            raise typer.Exit(1)
        if not remote_why.startswith(NO_GOAL_MATCHES):
            # Several of the Brain's goals match: say so, do not settle it with a local copy.
            ch.error(remote_why, "list them with: navig goal list")
            raise typer.Exit(1)
    goal, why = find_goal(goal_ref, local)
    if goal is not None:
        return goal
    ch.error(why, "list them with: navig goal list")
    raise typer.Exit(1)


def _brain_act(goal: dict[str, Any], action: str, *, text: str = "", later: bool = False) -> dict[str, Any]:
    """One action on a Brain goal: the goal as it is afterwards (with ``_note``), or exit 1."""
    from navig.brain.client import BrainUnavailable

    try:
        result = _brain_client().standing_goal_act(str(goal["id"]), action, text=text, later=later) or {}
    except BrainUnavailable as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if not result.get("done"):
        ch.error(str(result.get("note") or "the Brain refused it"))
        raise typer.Exit(1)
    return {**(result.get("goal") or goal), "_note": str(result.get("note") or "")}


def _esc(text: Any) -> str:
    from rich.markup import escape

    return escape(str(text if text is not None else ""))


def _public(goal: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "title", "objective", "every", "grant_scope", "run_state", "cycles_run",
            "max_cycles", "fail_streak", "last_run_at", "last_report", "last_error",
            "last_receipt_id", "created_at")
    return {k: goal.get(k) for k in keys}


@goal_app.command("add")
def goal_add(
    objective: str = typer.Argument(..., help="What you want achieved, in plain words."),
    every: str = typer.Option("every 1 hour", "--every", "-e",
                              help="How often to work on it: 30m, 6h, 1d, 'daily at 9am', or cron."),
    title: str = typer.Option("", "--title", "-t", help="Short name (default: the objective, shortened)."),
    grant: str = typer.Option("readonly", "--grant",
                              help="What each cycle may do unattended: 'readonly' (look only), "
                                   "'workspace' (also write notes, wiki pages and tasks), "
                                   "'web' (also use websites; asks before it pays, sends or submits) or "
                                   "'full' (build: write files, run commands, browse)."),
    max_cycles: int = typer.Option(24, "--max-cycles", min=1, max=1000,
                                   help="Stop after this many cycles even if not done."),
    as_json: bool = typer.Option(False, "--json", help="Print the created goal as JSON."),
) -> None:
    """Start a standing goal. Its first cycle runs at the first scheduled time."""
    from navig.missions.standing_goals import GRANT_LABELS, GRANTS, schedule
    from navig.scheduler.cron_service import CronParser

    objective = objective.strip()
    if not objective:
        ch.error("the objective is empty")
        raise typer.Exit(1)
    if grant not in GRANTS:
        ch.error(f"unknown grant '{grant}'", f"available: {', '.join(GRANTS)}")
        raise typer.Exit(1)
    schedule_text = _normalize_every(every)
    ok, why = CronParser.validate(schedule_text)
    if not ok:
        ch.error(f"can't schedule '{every}': {why}", "try 30m, 6h, 1d or 'daily at 9am'")
        raise typer.Exit(1)

    name = title.strip() or (objective if len(objective) <= 60 else objective[:57].rstrip() + "…")
    store = _store()
    goal = store.create_pursuit(
        name, objective=objective, every=schedule_text, grant_scope=grant, max_cycles=max_cycles
    )
    try:
        job = schedule(goal)
    except Exception as exc:  # noqa: BLE001 — never leave a goal that nothing will ever run
        store.delete_goal(goal["id"])
        ch.error(f"couldn't schedule the goal: {exc}")
        raise typer.Exit(1) from exc

    if as_json:
        ch.emit_json({**_public(goal), "next_run": job.get("next_run")})
        return
    ch.success(f"Standing goal started · {goal['id']}")
    ch.kv("Objective", objective)
    ch.kv("Schedule", schedule_text)
    ch.kv("Next cycle", job.get("next_run") or "—")
    ch.kv("Limit", f"{max_cycles} cycles · {GRANT_LABELS[grant]}")
    if grant == "full":
        ch.warning(_FULL_WARNING)
    ch.dim(f"  run one now: navig goal run {goal['id']}")


#: Said whenever a goal is given the full grant.
_FULL_WARNING = (
    "full grant: its cycles write files, run commands and use a browser on this machine "
    "without asking (each call is audited). Stop it with: navig goal pause <id>"
)


@goal_app.command("build")
def goal_build(
    what: str = typer.Argument(..., help="What to build, in plain words."),
    every: str = typer.Option("every 1 hour", "--every", "-e",
                              help="How often it keeps working: 30m, 6h, 1d, 'daily at 9am', or cron."),
    title: str = typer.Option("", "--title", "-t", help="Short name (default: the text, shortened)."),
    max_cycles: int = typer.Option(12, "--max-cycles", min=1, max=1000,
                                   help="Stop after this many cycles even if not done."),
    no_run: bool = typer.Option(False, "--no-run", help="Only create it; the first cycle waits for the schedule."),
) -> None:
    """Start a goal that builds on its own (full grant) and run its first cycle now.

    It gets its own folder, writes files, runs commands and uses a browser without
    asking, then reports what it built. See the result with `navig goal files` and
    `navig goal open`.
    """
    from navig.missions.standing_goals import schedule
    from navig.scheduler.cron_service import CronParser

    what = what.strip()
    if not what:
        ch.error("say what to build")
        raise typer.Exit(1)
    schedule_text = _normalize_every(every)
    ok, why = CronParser.validate(schedule_text)
    if not ok:
        ch.error(f"can't schedule '{every}': {why}", "try 30m, 6h, 1d or 'daily at 9am'")
        raise typer.Exit(1)
    name = title.strip() or (what if len(what) <= 60 else what[:57].rstrip() + "…")
    store = _store()
    goal = store.create_pursuit(
        name, objective=what, every=schedule_text, grant_scope="full", max_cycles=max_cycles
    )
    try:
        job = schedule(goal)
    except Exception as exc:  # noqa: BLE001 — never leave a goal that nothing will ever run
        store.delete_goal(goal["id"])
        ch.error(f"couldn't schedule the goal: {exc}")
        raise typer.Exit(1) from exc
    ch.success(f"Build goal started · {goal['id']}")
    ch.kv("Builds", what)
    ch.kv("Schedule", f"{schedule_text} · next {job.get('next_run') or '—'}")
    ch.warning(_FULL_WARNING)
    if no_run:
        ch.dim(f"  run a cycle now: navig goal run {goal['id']}")
        return
    goal_run(goal["id"])
    ch.dim(f"  see what it built: navig goal files {goal['id']} · open it: navig goal open {goal['id']}")


def _print_built(goal_id: str) -> None:
    """Where a build goal's work is and how to open it. Prints nothing for a goal with no folder."""
    from navig.missions import goal_workspace

    folder = goal_workspace.goal_dir(goal_id)
    if not folder.is_dir():
        return
    count = len(goal_workspace.list_files(goal_id, limit=goal_workspace.MAX_WALK_FILES))
    ch.kv("Built", f"{count} file(s) · {folder}")
    link = goal_workspace.share_url(goal_id)
    if link:
        ch.kv("View it", link)
    ch.dim(f"  list them: navig goal files {goal_id} · open the page: navig goal open {goal_id}")


def _brain_files(goal_id: str, path: str = "") -> Any:
    """Read a goal's folder from the Brain over this machine's link. ``None`` when unlinked.

    With *path* it returns the file's bytes; without, the listing dict. A linked machine
    reaches the Brain with its own token (``navig.brain.client``), not the deck key.
    """
    from navig.brain.client import client_for_state
    from navig.brain.link import read_brain_link_state

    client = client_for_state(read_brain_link_state())
    if client is None:
        return None
    if path:
        return client.standing_goal_file(goal_id, path)
    return client.standing_goal_files(goal_id)


def _goal_listing(goal_ref: str) -> tuple[str, dict[str, Any], bool]:
    """``(goal id, listing, is_local)``: this machine's folder, else the brain's."""
    from navig.missions import goal_workspace
    from navig.missions.standing_goals import find_goal

    store = _store()
    local, _why = find_goal(goal_ref, store.list_pursuits())
    if local is not None:
        goal_id = str(local["id"])
        return goal_id, {
            "goal_id": goal_id,
            "files": goal_workspace.list_files(goal_id, limit=2000),
            "main_page": goal_workspace.main_page(goal_id),
            "last_cycle": goal_workspace.last_cycle_files(goal_id),
            "link": goal_workspace.share_url(goal_id),
        }, True
    try:
        listing = _brain_files(goal_ref)
    except Exception as exc:  # noqa: BLE001 — the brain is optional; say what happened
        ch.error(f"no goal '{goal_ref}' here, and the brain did not answer: {exc}")
        raise typer.Exit(1) from exc
    if not listing:
        ch.error(f"no standing goal matches '{goal_ref}'", "list them: navig goal list")
        raise typer.Exit(1)
    return str(listing.get("goal_id") or goal_ref), listing, False


@goal_app.command("files")
def goal_files(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF + " Here or on the Brain."),
    as_json: bool = typer.Option(False, "--json", help="Print as JSON."),
) -> None:
    """What a build goal has made: the files in its folder, newest first."""
    from navig.console_helper import Table

    goal_id, listing, is_local = _goal_listing(goal_ref)
    files = listing.get("files") or []
    if as_json:
        ch.emit_json(listing)
        return
    if not files:
        ch.info(f"'{goal_id}' has built nothing yet · run a cycle: navig goal run {goal_id}")
        return
    newest = set(listing.get("last_cycle") or [])
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("File")
    table.add_column("Size", no_wrap=True, justify="right")
    table.add_column("Changed", no_wrap=True)
    table.add_column("", no_wrap=True)
    for row in files[:60]:
        mark = "[green]● last cycle[/green]" if row["path"] in newest else "[dim]○[/dim]"
        table.add_row(_esc(row["path"]), f"{row['size']:,}", str(row["modified"]).replace("T", " ")[:16], mark)
    ch.console.print(table)
    if len(files) > 60:
        ch.dim(f"  … and {len(files) - 60} more (--json lists all)")
    where = "this machine" if is_local else "the brain"
    link = listing.get("link") or ""
    page = listing.get("main_page")
    ch.dim(f"  {len(files)} file(s) on {where}" + (f" · open {page}: navig goal open {goal_id}" if page else ""))
    if link:
        ch.console.print(f"  [dim]view it from any device:[/dim] {link}", soft_wrap=True, highlight=False)


@goal_app.command("link")
def goal_link(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    page: str = typer.Option("", "--page", "-p", help="File to link (default: its index.html or newest page)."),
) -> None:
    """Print a link to what a build goal made — open it from any device for 7 days.

    The link is signed and read-only, opens that one goal's folder, and stops working
    when it expires. Turn links off with: navig config set goals.share_links false
    """
    from navig.missions import goal_workspace

    goal = _resolve(goal_ref)
    target = page.strip() or goal_workspace.main_page(goal["id"])
    if not target:
        ch.error("this goal has not built a page yet", f"see its files: navig goal files {goal['id']}")
        raise typer.Exit(1)
    url = goal_workspace.share_url(goal["id"], target)
    if not url:
        ch.error(
            "no link can be made here",
            "it needs goals.share_links on, a deck key, and cloud.lighthouse_url (navig lighthouse login)",
        )
        raise typer.Exit(1)
    ch.console.print(url, soft_wrap=True, highlight=False)
    ch.dim("  valid 7 days · read-only · anyone with the link can open this goal's files")


#: `navig goal open` copies at most this much from the brain before it opens a page.
_OPEN_MAX_FILES = 300
_OPEN_MAX_BYTES = 80 * 1024 * 1024


@goal_app.command("open")
def goal_open(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF + " Here or on the Brain."),
    page: str = typer.Option("", "--page", "-p", help="File to open (default: its index.html or newest page)."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Only print where the page is."),
) -> None:
    """Open what a build goal made in your browser.

    A goal on this machine opens straight from its folder. A goal on the brain is
    copied here first (its files only, never its browser profile), then opened.
    """
    from navig.missions import goal_workspace
    from navig.platform import paths

    goal_id, listing, is_local = _goal_listing(goal_ref)
    target = page.strip() or listing.get("main_page")
    if not target:
        ch.error("this goal has not built a page yet", f"see its files: navig goal files {goal_id}")
        raise typer.Exit(1)
    if is_local:
        root = goal_workspace.goal_dir(goal_id)
    else:
        root = paths.cache_dir() / "goal-preview" / goal_id
        files = (listing.get("files") or [])[:_OPEN_MAX_FILES]
        root.mkdir(parents=True, exist_ok=True)
        copied = 0
        for row in files:
            # The listing came over the network: a path that leaves the folder is dropped.
            dest = goal_workspace.resolve_inside(root, str(row.get("path") or ""))
            if dest is None or dest == root.resolve() or copied + int(row.get("size") or 0) > _OPEN_MAX_BYTES:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(_brain_files(goal_id, row["path"]))
            copied += int(row.get("size") or 0)
        ch.dim(f"  copied {len(files)} file(s) from the brain to {root}")
    local = goal_workspace.resolve_inside(root, target)
    if local is None or not local.is_file():
        ch.error(f"no such page: {target}", f"see its files: navig goal files {goal_id}")
        raise typer.Exit(1)
    if no_browser:
        ch.info(str(local))
        return
    import webbrowser

    if not webbrowser.open(local.as_uri()):
        ch.warning(f"no browser to open here · the page is at {local}")
        raise typer.Exit(1)
    ch.success(f"Opened {target} · {local}")


def _next_cell(goal: dict[str, Any]) -> str:
    """When a goal next does something: its next cycle, or its next reminder while it waits."""
    from navig.missions.standing_goals import find_job

    state = goal.get("run_state")
    if state not in ("active", "paused"):
        return "[dim]—[/dim]"
    if goal.get("_brain"):
        job = {"next_run": goal.get("next_run")}  # read on the Brain, where the schedule is
    else:
        try:
            job = find_job(goal["id"])
        except Exception:  # noqa: BLE001 — the schedule lookup is informational
            job = None
    when = str((job or {}).get("next_run") or "")[:16].replace("T", " ")
    if not when:
        return "[dim]—[/dim]"
    return f"[yellow]reminds {when}[/yellow]" if state == "paused" else when


#: Terminal width from which `goal list` shows every column.
_LIST_WIDE_AT = 110


@goal_app.command("list")
def goal_list(
    all_goals: bool = typer.Option(False, "--all", "-a", help="Include finished goals."),
    as_json: bool = typer.Option(False, "--json", help="Print as JSON."),
) -> None:
    """Your standing goals and where each one is."""
    from navig.console_helper import Table
    from navig.missions.standing_goals import can_resume

    goals = _store().list_pursuits()
    on_brain = False
    stranded: list[dict[str, Any]] = []
    # A linked machine shows its Brain's goals — those are the ones that run. Goals still
    # stored here (from before it was linked) used to be listed INSTEAD, so the operator
    # saw three paused goals with no cycles while the live ones worked elsewhere.
    remote = _brain_goals(include_finished=all_goals)
    if remote is not None:
        stranded, goals, on_brain = goals, remote, True
    if not all_goals and not on_brain:
        # "In progress" includes a goal stopped by failed cycles that can still be
        # resumed: hiding it made a goal that needs attention look finished.
        goals = [g for g in goals if g.get("run_state") == "active" or can_resume(g)]
    if as_json:
        ch.emit_json([{k: v for k, v in g.items() if not k.startswith("_")} if on_brain else _public(g)
                      for g in goals])
        return
    if not goals:
        ch.info("No standing goals" + ("" if all_goals else " in progress")
                + " · start one with navig goal add \"<objective>\" --every 6h")
        _stranded_note(stranded)
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("ID", no_wrap=True, style="dim")
    table.add_column("Goal")
    table.add_column("State", no_wrap=True)
    table.add_column("Cycles", no_wrap=True, justify="right")
    # Seven fixed-width columns need about 110 cells. In a narrower terminal (80 over
    # SSH) Rich shrank every one of them: the id was cut, so it could not be copied
    # into the next command, and the goal's name disappeared. The id, name, state and
    # next run are what the list is for; the schedule and last run are in `goal show`.
    wide = ch.console.width >= _LIST_WIDE_AT
    if wide:
        table.add_column("Every", no_wrap=True)
        table.add_column("Last run", no_wrap=True)
    table.add_column("Next", no_wrap=True)
    for g in goals:
        row = [
            g["id"],
            _esc(g["title"]),
            _STATE_STYLE.get(g.get("run_state") or "", _esc(g.get("run_state"))),
            f"{g.get('cycles_run', 0)}/{g.get('max_cycles')}",
        ]
        if wide:
            row += [_esc(g.get("every")), (g.get("last_run_at") or "—")[:16].replace("T", " ")]
        table.add_row(*row, _next_cell(g))
    ch.console.print(table)
    active = sum(1 for g in goals if g.get("run_state") == "active")
    where = " · on your Brain" if on_brain else ""
    ch.dim(f"{active}/{len(goals)} active{where} · details: navig goal show <a word from its name>")
    waiting = next((g for g in goals if g.get("waiting_on_you")), None)
    if waiting:
        word = _short_name(waiting, goals)
        ch.dim(f"did what a goal asked? tell it: navig goal answer {word} \"what you did\"")
    _stranded_note(stranded)


def _stranded_note(stranded: list[dict[str, Any]]) -> None:
    """Say that goals stored on this linked machine exist and never run here."""
    if not stranded:
        return
    ids = " ".join(str(g["id"]) for g in stranded[:6])
    count = f"{len(stranded)} older goal" + ("" if len(stranded) == 1 else "s")
    ch.dim(
        f"{count} stored on this machine never run here (goals run on your Brain): {ids}"
        " · look at one with navig goal show <id>, drop it with navig goal remove <id>"
    )


def _short_name(goal: dict[str, Any], goals: list[dict[str, Any]]) -> str:
    """The first word of the goal's name that names only it — what to type instead of the id."""
    import re

    from navig.missions.standing_goals import find_goal

    words = re.findall(r"\w{4,}", str(goal.get("title") or "").casefold())
    for word in words:
        found, _ = find_goal(word, goals)
        if found is not None and found.get("id") == goal.get("id"):
            return word
    return str(goal.get("id"))


def _show_brain(goal: dict[str, Any], *, as_json: bool) -> None:
    """`goal show` for a goal on the Brain: where it stands and what it asks."""
    if as_json:
        ch.emit_json({k: v for k, v in goal.items() if not k.startswith("_")})
        return
    ch.header(str(goal.get("title")))
    ch.kv("Objective", _esc(goal.get("objective")))
    state = "paused, waiting on you" if goal.get("waiting_on_you") else str(goal.get("run_state"))
    ch.kv("State", state)
    ch.kv("Cycles", f"{goal.get('cycles_run', 0)} of {goal.get('max_cycles')}")
    ch.kv("Schedule", _esc(goal.get("every")))
    if goal.get("next_run"):
        ch.kv("Next reminder" if goal.get("waiting_on_you") else "Next cycle", str(goal["next_run"]))
    ch.kv("Runs on", "your Brain")
    if goal.get("last_error"):
        ch.warning(f"the latest cycle did not finish: {goal['last_error']}")
    for answer in goal.get("pending_answers") or []:
        ch.dim(f"  your answer, read at the next cycle: {_esc(answer)}")
    if goal.get("report"):
        ch.panel(_esc(goal["report"]), title="Latest report")
    if goal.get("waiting_on_you"):
        ch.dim(f"  done what it asks? navig goal answer {goal['id']} \"what you did\"")


@goal_app.command("show")
def goal_show(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    as_json: bool = typer.Option(False, "--json", help="Print as JSON."),
) -> None:
    """Everything about one goal, including its latest report and receipt."""
    from navig.missions.standing_goals import can_resume, find_job

    goal = _resolve(goal_ref, brain=True)
    if goal.get("_brain"):
        _show_brain(goal, as_json=as_json)
        return
    job = None
    try:
        # A goal waiting on the operator keeps its schedule (it reminds them), so a
        # paused goal may have a job too.
        job = find_job(goal["id"]) if goal.get("run_state") in ("active", "paused") else None
    except Exception:  # noqa: BLE001 — the schedule lookup is informational
        job = None
    reminds = goal.get("run_state") == "paused" and job is not None
    if as_json:
        ch.emit_json({**_public(goal), "next_run": (job or {}).get("next_run"), "reminds": reminds})
        return
    ch.header(goal["title"])
    ch.kv("Objective", goal.get("objective"))
    ch.kv("State", goal.get("run_state"))
    ch.kv("Cycles", f"{goal.get('cycles_run', 0)} of {goal.get('max_cycles')}")
    ch.kv("Schedule", goal.get("every"))
    if goal.get("run_state") == "active":
        ch.kv("Next cycle", (job or {}).get("next_run") or "not scheduled — run: navig goal resume")
    elif reminds:
        ch.kv("Waiting on you", "it reminds you at each scheduled time and spends no cycle")
        ch.kv("Next reminder", f"{job.get('next_run') or '—'} · done what it asks? navig goal resume {goal['id']}")
    elif can_resume(goal):
        ch.kv("Next cycle", f"none while {goal.get('run_state')} — navig goal resume {goal['id']}")
    ch.kv("Last run", goal.get("last_run_at") or "—")
    _print_built(goal["id"])
    if goal.get("last_receipt_id"):
        ch.kv("Receipt", goal["last_receipt_id"])
        ch.dim(f"  verify: navig block verify-receipt {goal['last_receipt_id']}")
    failure = (goal.get("last_error") or "").strip()
    if failure:
        ch.warning(f"the latest cycle did not finish: {failure}")
    from navig.missions.standing_goals import is_stray_preamble, strip_lead_in

    report = strip_lead_in(goal.get("last_report") or "")
    if is_stray_preamble(report):
        from navig.missions.standing_goals import recover_report

        earlier = recover_report(goal)
        if earlier:
            ch.panel(_esc(earlier["report"]), title=f"Last good report (cycle {earlier.get('cycle')})")
        else:
            ch.dim("  No cycle has produced a report yet.")
    elif report:
        ch.panel(_esc(report), title="Last good report" if failure else "Latest report")


@goal_app.command("run")
def goal_run(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
) -> None:
    """Run one cycle now and print what it found (counts toward the cycle limit)."""
    goal = _resolve(goal_ref, brain=True)
    if goal.get("run_state") != "active":
        ch.error(f"goal is {goal.get('run_state')}", "resume it first: navig goal resume " + goal["id"])
        raise typer.Exit(1)
    if goal.get("_brain"):
        _brain_act(goal, "run")
        ch.success(f"Started on your Brain · {goal['title']}")
        ch.dim("  a cycle takes a few minutes; its report arrives as a notification · navig goal show "
               + str(goal["id"]))
        return

    ch.step("Working on it — one cycle can take a few minutes…")
    outcome = _run_via_daemon(goal)
    if outcome is None:
        outcome = _run_inline(goal)

    after = _store().get_goal(goal["id"]) or goal
    if after.get("cycles_run", 0) <= goal.get("cycles_run", 0):
        ch.error(f"no cycle ran: {outcome}")
        raise typer.Exit(1)
    failed = bool(after.get("fail_streak", 0))
    report = (after.get("last_report") or "").strip()
    if report and not failed:
        ch.panel(_esc(report), title=f"Cycle {after.get('cycles_run')} report")
    state = after.get("run_state")
    if failed and state == "active":
        why = (after.get("last_error") or "").strip()
        ch.warning(f"this cycle failed ({after['fail_streak']} in a row) · {why or outcome}")
        raise typer.Exit(1)
    if state == "stopped":
        ch.warning(f"goal stopped · {outcome}")
    elif state == "paused":
        ch.warning(f"goal paused, waiting on you · resume with: navig goal resume {goal['id']}")
    else:
        ch.success(outcome)


@goal_app.command("history")
def goal_history(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    cycle: int = typer.Option(0, "--cycle", "-c", min=0, help="Print this cycle's full report."),
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=500, help="How many cycles to list."),
    as_json: bool = typer.Option(False, "--json", help="Print as JSON (includes each report)."),
) -> None:
    """The goal's past cycles: when, how each ended, its receipt — and any one report."""
    from navig.console_helper import Table
    from navig.missions.standing_goals import history, summary_line

    goal = _resolve(goal_ref, brain=True)
    if goal.get("_brain"):
        from navig.brain.client import BrainUnavailable

        try:
            rows = list(
                (_brain_client().standing_goal_history(goal["id"], limit=500 if cycle else limit) or {})
                .get("cycles") or []
            )
        except BrainUnavailable as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
    else:
        rows = history(goal["id"], limit=500 if cycle else limit)
    if cycle:
        rows = [r for r in rows if r.get("cycle") == cycle]
        if not rows:
            ch.error(f"cycle {cycle} is not on record", f"list them: navig goal history {goal['id']}")
            raise typer.Exit(1)
    if as_json:
        ch.emit_json(rows)
        return
    if not rows:
        ch.info(f"No cycle of '{goal['title']}' is on record yet · run one: navig goal run {goal['id']}")
        return
    if cycle:
        row = rows[0]
        text = row.get("report") or row.get("error") or "(no report)"
        ch.panel(_esc(text), title=f"Cycle {cycle} · {row.get('verdict') or row.get('status')}")
        if row.get("receipt_id"):
            ch.dim(f"  verify: navig block verify-receipt {row['receipt_id']}")
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Cycle", no_wrap=True, justify="right")
    table.add_column("When", no_wrap=True)
    table.add_column("Result", no_wrap=True)
    table.add_column("Receipt", no_wrap=True, style="dim")
    table.add_column("Summary")
    for row in rows:
        ok = row.get("status") == "succeeded"
        result = {
            "done": "[cyan]✓ done[/cyan]",
            "blocked": "[yellow]‖ waiting on you[/yellow]",
            "continue": "[green]● continuing[/green]",
        }.get(row.get("verdict") or "", f"[red]✗ {_esc(row.get('status'))}[/red]") if ok else f"[red]✗ {_esc(row.get('status'))}[/red]"
        text = (row.get("report") if ok else row.get("error")) or ""
        first = summary_line(text) if ok else next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        table.add_row(
            str(row.get("cycle") or "?"),
            str(row.get("started_at") or "—")[:16].replace("T", " "),
            result,
            str(row.get("receipt_id") or "—")[:8],
            _esc(first if len(first) <= 90 else first[:89].rstrip() + "…"),
        )
    ch.console.print(table)
    ch.dim(f"one report in full: navig goal history {goal['id']} --cycle <n>")


def _run_via_daemon(goal: dict[str, Any]) -> str | None:
    """Ask the running gateway to run the cycle (its scheduler owns the mission store).

    Returns None when there is no reachable daemon — then the cycle runs in this
    process, which is safe exactly because nothing else is writing that store.
    """
    from navig.missions.standing_goals import run_via_daemon

    return run_via_daemon(goal)


def _run_inline(goal: dict[str, Any]) -> str:
    import asyncio
    from types import SimpleNamespace

    from navig.missions.standing_goals import run_goal_cycle

    gateway = None
    try:
        from navig.config import get_config_manager

        gateway = SimpleNamespace(config_manager=get_config_manager())
    except Exception:  # noqa: BLE001 — the executor runs without config too
        gateway = None
    return asyncio.run(run_goal_cycle(gateway, goal["id"]))


@goal_app.command("pause")
def goal_pause(goal_ref: str = typer.Argument(..., help=_GOAL_REF)) -> None:
    """Stop scheduling cycles, keeping the goal's history. On a goal that is waiting on
    you, this stops its reminders."""
    from navig.missions.standing_goals import pause_goal

    goal = _resolve(goal_ref, brain=True)
    if goal.get("_brain"):
        _brain_act(goal, "pause")
    else:
        paused, why = pause_goal(goal["id"], store=_store())
        if paused is None:
            ch.error(why)
            raise typer.Exit(1)
    ch.success(f"Paused · {goal['title']}")
    ch.dim(f"  resume with: navig goal resume {goal['id']}")


@goal_app.command("edit")
def goal_edit(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    objective: str = typer.Option(None, "--objective", "-o", help="New objective, in plain words."),
    title: str = typer.Option(None, "--title", "-t", help="New short name."),
    every: str = typer.Option(None, "--every", "-e", help="New schedule: 30m, 6h, 1d, 'daily at 9am', or cron."),
    max_cycles: int = typer.Option(None, "--max-cycles", min=1, max=1000, help="New cycle limit."),
    as_json: bool = typer.Option(False, "--json", help="Print the edited goal as JSON."),
) -> None:
    """Change a goal's objective, name, schedule or cycle limit, keeping its history."""
    from navig.missions.standing_goals import edit_goal

    goal = _resolve(goal_ref)
    edited, why = edit_goal(
        goal["id"], objective=objective, title=title,
        every=_normalize_every(every) if every is not None else None,
        max_cycles=max_cycles, store=_store(),
    )
    if edited is None:
        ch.error(why, "e.g. navig goal edit <id> --objective \"…\" --every 1d")
        raise typer.Exit(1)
    if as_json:
        ch.emit_json({**_public(edited), "next_run": edited.get("next_run")})
        return
    ch.success(f"Edited · {edited['title']} · the next cycle uses it")
    if objective is not None:
        ch.kv("Objective", edited.get("objective"))
    if every is not None:
        ch.kv("Schedule", edited.get("every"))
        ch.kv("Next cycle", edited.get("next_run") or "— (not scheduled while paused)")
    if max_cycles is not None:
        ch.kv("Limit", f"{edited.get('max_cycles')} cycles")


@goal_app.command("grant")
def goal_grant(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    grant: str = typer.Argument(
        "", help="'readonly' (look only), 'workspace' (also write notes, wiki pages and tasks), "
                 "'web' (also use websites; asks before it pays, sends or submits) or"
                 " 'full' (build: write files, run commands, browse)."
    ),
) -> None:
    """Show or change what the goal's cycles may do unattended."""
    from navig.missions.standing_goals import GRANT_LABELS, GRANTS, grant_of, set_grant

    goal = _resolve(goal_ref)
    if grant:
        changed, why = set_grant(goal["id"], grant.strip().lower(), store=_store())
        if changed is None:
            ch.error(why)
            raise typer.Exit(1)
        goal = changed
    held = grant_of(goal)
    line = f"'{goal['title']}' holds the {held} grant · {GRANT_LABELS[held]}"
    if grant:
        ch.success(f"{line} · from the next cycle")
        if held == "full":
            ch.warning(_FULL_WARNING)
    else:
        ch.info(f"{line} · change: navig goal grant {goal['id']} {'|'.join(GRANTS)}")


@goal_app.command("resume")
def goal_resume(goal_ref: str = typer.Argument(..., help=_GOAL_REF)) -> None:
    """Start scheduling a paused goal again — or one that stopped after failed cycles."""
    from navig.missions.standing_goals import can_resume, resume_goal

    goal = _resolve(goal_ref, brain=True)
    if goal.get("_brain"):
        resumed = _brain_act(goal, "resume")
    else:
        resumed, why = resume_goal(goal["id"], store=_store())
        if resumed is None:
            hint = (
                None if can_resume(goal) or goal.get("run_state") == "active"
                else "start a new one with: navig goal add"
            )
            ch.error(why, hint)
            raise typer.Exit(1)
    ch.success(f"Resumed · {goal['title']}")
    ch.kv("Next cycle", resumed.get("next_run") or "—")


@goal_app.command("answer")
def goal_answer(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    text: str = typer.Argument(..., help="What you did or decided, in your own words."),
    later: bool = typer.Option(False, "--later", help="Keep the answer for the next scheduled cycle; do not run one now."),
) -> None:
    """Tell a goal what you did or decided — it reads it, and starts again if it was waiting on you.

    The same as the card's Answer button:  navig goal answer licence "enrolled at the school on rue X"
    """
    from navig.missions.standing_goals import answer_goal

    goal = _resolve(goal_ref, brain=True)
    if goal.get("_brain"):
        # The Brain starts the cycle that reads the answer, unless --later defers it.
        after = _brain_act(goal, "answer", text=text, later=later)
        ch.success(f"Told · {goal['title']}")
        if after.get("_note") == "started":
            ch.dim("  it is working on it now — the report arrives as a notification in a few minutes")
        else:
            ch.dim(f"  kept for its next cycle · {after.get('next_run') or 'navig goal show ' + str(goal['id'])}")
        return

    changed, why = answer_goal(goal["id"], text, store=_store())
    if changed is None:
        ch.error(why)
        raise typer.Exit(1)
    ch.success(f"Told · {goal['title']}")
    if later or changed.get("run_state") != "active":
        ch.dim(f"  kept for its next cycle · {changed.get('next_run') or 'navig goal show ' + str(goal['id'])}")
        return
    goal_run(str(goal["id"]))


@goal_app.command("done")
def goal_done(goal_ref: str = typer.Argument(..., help=_GOAL_REF)) -> None:
    """Say the goal is met: no more cycles, its history is kept."""
    from navig.missions.standing_goals import finish_goal

    goal = _resolve(goal_ref, brain=True)
    if goal.get("_brain"):
        _brain_act(goal, "done")
    else:
        finished, why = finish_goal(goal["id"], store=_store())
        if finished is None:
            ch.error(why)
            raise typer.Exit(1)
    ch.success(f"Done · {goal['title']}")


@goal_app.command("remove")
def goal_remove(
    goal_ref: str = typer.Argument(..., help=_GOAL_REF),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
    files: bool = typer.Option(False, "--files", help="Also delete the folder of what it built."),
) -> None:
    """Delete a goal and its schedule. Its mission receipts are kept, and so is the folder
    of what it built unless you pass --files."""
    from navig.missions import goal_workspace
    from navig.missions.standing_goals import unschedule

    goal = _resolve(goal_ref)
    if not yes and not typer.confirm(f"Remove standing goal '{goal['title']}'?", default=False):
        ch.info("Kept.")
        return
    folder = goal_workspace.goal_dir(goal["id"])
    built = len(goal_workspace.list_files(goal["id"], limit=goal_workspace.MAX_WALK_FILES)) if folder.exists() else 0
    unschedule(goal["id"])
    _store().delete_goal(goal["id"])
    ch.success(f"Removed · {goal['title']}")
    if not folder.exists():
        return
    if files:
        if goal_workspace.remove_folder(goal["id"]):
            ch.dim(f"  deleted its folder ({built} file(s)) · {folder}")
        else:
            ch.warning(f"its folder could not be fully deleted · {folder}")
            raise typer.Exit(1)
    else:
        ch.info(f"What it built is kept ({built} file(s)) · {folder}")
        ch.dim("  remove a goal together with its folder: navig goal remove <id> --files")


# ---------------------------------------------------------------------------
# Session goals — the <goal_round> loop inside one NAVIG OS session.
# Distinct from the standing goals above: no cron, no missions — the OS session
# itself injects a round each time it goes idle until the goal completes,
# blocks, or spends its round budget.
# ---------------------------------------------------------------------------

session_app = typer.Typer(
    name="session",
    help="Session goals — a goal one NAVIG OS session works until done",
    no_args_is_help=True,
)
goal_app.add_typer(session_app, name="session")

GOAL_PHASE_STYLE = {
    "active": "[green]● active[/green]",
    "paused": "[yellow]‖ paused[/yellow]",
    "blocked": "[red]■ blocked[/red]",
    "complete": "[cyan]✓ complete[/cyan]",
}


def _os_call(channel: str, *args: Any) -> Any:
    """One RPC to the running NAVIG OS server; honest error + exit 1 otherwise."""
    from navig.cloud.os_rpc import OsRpcError, call

    try:
        return call(channel, *args)
    except OsRpcError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc


def _goal_enabled() -> bool:
    from navig import config as cfg  # noqa: PLC0415 — lazy: help must stay fast
    from navig.core.coerce import coerce_bool

    try:
        raw = cfg.get("goal.enabled")
    except Exception:  # noqa: BLE001 — unreadable config: the shipped default applies
        raw = None
    return coerce_bool(raw, default=True)


def _default_max_rounds() -> int:
    from navig import config as cfg  # noqa: PLC0415
    from navig.core.coerce import coerce_int

    try:
        raw = cfg.get("goal.max_rounds")
    except Exception:  # noqa: BLE001
        raw = None
    return coerce_int(raw, default=12, minimum=1)


def _resolve_session(ref: str) -> dict[str, Any]:
    """A session by exact id, unique id prefix, or exact name; exits 1 otherwise."""
    sessions = _os_call("sessions:get") or []
    ref = ref.strip()
    exact = [s for s in sessions if s.get("id") == ref]
    matches = exact or [s for s in sessions if str(s.get("id") or "").startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        by_name = [s for s in sessions if s.get("name") == ref]
        if len(by_name) == 1:
            return by_name[0]
        ch.error(f"no session matches '{ref}'", "list them with: navig goal session list")
    else:
        ch.error(f"'{ref}' matches {len(matches)} sessions — use more of the id")
    raise typer.Exit(1)


def _session_goal_or_exit(session: dict[str, Any]) -> dict[str, Any]:
    goal = session.get("goal")
    if not isinstance(goal, dict) or not goal:
        ch.error(
            f"session '{session.get('id')}' has no goal",
            "set one with: navig goal session set <session> \"<objective>\"",
        )
        raise typer.Exit(1)
    return goal


def _goal_public(goal: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "objective", "phase", "roundsStarted", "maxRounds", "revision",
            "blockedReason", "blockedStreak", "completionNote", "createdAt", "updatedAt")
    return {k: goal.get(k) for k in keys}


def _print_goal_row(session: dict[str, Any], goal: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        import json

        payload = _goal_public(goal)
        payload["sessionId"] = session.get("id")
        payload["sessionName"] = session.get("name")
        payload["armed"] = bool(session.get("goalArmed"))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    phase = str(goal.get("phase") or "?")
    style = GOAL_PHASE_STYLE.get(phase, phase)
    ch.kv("Session", f"{session.get('name') or '—'}  [dim]({session.get('id')})[/dim]")
    ch.kv("Objective", _esc(goal.get("objective")))
    ch.kv("Phase", style)
    ch.kv("Rounds", f"{goal.get('roundsStarted', 0)}/{goal.get('maxRounds', '?')}")
    armed = bool(session.get("goalArmed"))
    ch.kv("Loop", "[green]armed[/green]" if armed else "[yellow]disarmed[/yellow] (resume in the UI or with `resume`)")
    if goal.get("blockedReason"):
        ch.kv("Blocked", _esc(goal["blockedReason"]))
    if goal.get("completionNote"):
        ch.kv("Note", _esc(goal["completionNote"]))


@session_app.command("set")
def goal_session_set(
    session: str = typer.Argument(..., help="Session id (or unique prefix / exact name)."),
    objective: str = typer.Argument(..., help="What the session should achieve, in plain words."),
    max_rounds: int = typer.Option(
        None, "--max-rounds", min=1,
        help="Round budget (default: goal.max_rounds — 12).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the resulting goal as JSON."),
) -> None:
    """Give a NAVIG OS session a goal; it works the rounds until done or blocked."""
    if not _goal_enabled():
        ch.error("the session goal loop is disabled", "enable it: navig config set goal.enabled true")
        raise typer.Exit(1)
    target = _resolve_session(session)
    command: dict[str, Any] = {"type": "setGoal", "objective": objective.strip()}
    budget = max_rounds if max_rounds is not None else _default_max_rounds()
    if budget:
        command["maxRounds"] = budget
    result = _os_call("sessions:command", target.get("id"), command)
    goal = (result or {}).get("goal") if isinstance(result, dict) else None
    if not isinstance(goal, dict):
        goal = {**command, "phase": "active", "roundsStarted": 0}
    if as_json:
        _print_goal_row(target, goal, as_json=True)
        return
    ch.success(f"Goal set · {_esc(str(goal.get('objective') or objective)[:80])}")
    ch.kv("Rounds", f"0/{goal.get('maxRounds', budget)}")
    ch.dim(f"  watch with: navig goal session show {target.get('id')}")


@session_app.command("show")
def goal_session_show(
    session: str = typer.Argument(..., help="Session id (or unique prefix / exact name)."),
    as_json: bool = typer.Option(False, "--json", help="Print the goal as JSON."),
) -> None:
    """Show a session's goal: objective, phase, rounds, loop arming."""
    target = _resolve_session(session)
    goal = _session_goal_or_exit(target)
    _print_goal_row(target, goal, as_json=as_json)


@session_app.command("list")
def goal_session_list(
    as_json: bool = typer.Option(False, "--json", help="Print the sessions with goals as JSON."),
) -> None:
    """List every NAVIG OS session that has a goal."""
    sessions = _os_call("sessions:get") or []
    rows = [
        (s, g) for s in sessions
        if isinstance((g := s.get("goal")), dict) and g
    ]
    if as_json:
        import json

        print(json.dumps(
            [{
                "sessionId": s.get("id"), "sessionName": s.get("name"),
                "armed": bool(s.get("goalArmed")), **_goal_public(g),
            } for s, g in rows],
            ensure_ascii=False, indent=2,
        ))
        return
    if not rows:
        ch.info("no session has a goal", 'set one: navig goal session set <session> "<objective>"')
        return
    from navig.console_helper import Table

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Session", no_wrap=True)
    table.add_column("Phase", no_wrap=True)
    table.add_column("Rounds", no_wrap=True, justify="right")
    table.add_column("Loop", no_wrap=True)
    table.add_column("Objective")
    for s, g in rows:
        phase = str(g.get("phase") or "?")
        table.add_row(
            str(s.get("name") or s.get("id") or "?"),
            GOAL_PHASE_STYLE.get(phase, phase),
            f"{g.get('roundsStarted', 0)}/{g.get('maxRounds', '?')}",
            "[green]●[/green]" if s.get("goalArmed") else "[dim]○[/dim]",
            _esc(str(g.get("objective") or ""))[:70],
        )
    ch.console.print(table)


@session_app.command("pause")
def goal_session_pause(
    session: str = typer.Argument(..., help="Session id (or unique prefix / exact name)."),
) -> None:
    """Stop injecting rounds; the goal stays on the session, resumable."""
    target = _resolve_session(session)
    _session_goal_or_exit(target)
    result = _os_call("sessions:command", target.get("id"), {"type": "pauseGoal"})
    goal = (result or {}).get("goal") if isinstance(result, dict) else None
    ch.success(f"Paused · {_esc(str((goal or {}).get('objective') or ''))[:80]}")
    ch.dim(f"  resume with: navig goal session resume {target.get('id')}")


@session_app.command("resume")
def goal_session_resume(
    session: str = typer.Argument(..., help="Session id (or unique prefix / exact name)."),
) -> None:
    """Re-arm a paused goal so the session works it again."""
    target = _resolve_session(session)
    _session_goal_or_exit(target)
    # The OS refuses a resume whose round budget is spent; _os_call surfaces that.
    result = _os_call("sessions:command", target.get("id"), {"type": "resumeGoal"})
    goal = (result or {}).get("goal") if isinstance(result, dict) else None
    ch.success(f"Resumed · {_esc(str((goal or {}).get('objective') or ''))[:80]}")
    ch.kv("Rounds", f"{(goal or {}).get('roundsStarted', 0)}/{(goal or {}).get('maxRounds', '?')}")


@session_app.command("complete")
def goal_session_complete(
    session: str = typer.Argument(..., help="Session id (or unique prefix / exact name)."),
    evidence: str = typer.Option(
        ...,
        "--evidence",
        "-e",
        help="What you verified: commands run and their output, files changed, tests observed.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print the resulting goal as JSON."),
) -> None:
    """Close an active goal as the operator, WITH evidence (human override).

    Same evidence assessment the model faces: substantive text, not a restatement
    of the objective, and any cited paths must exist on disk. Recorded as
    'closed by operator: …' so the UI, show --json and get_goal can tell it apart
    from a model completion.
    """
    target = _resolve_session(session)
    _session_goal_or_exit(target)
    result = _os_call(
        "sessions:command",
        target.get("id"),
        {"type": "completeGoal", "evidence": evidence.strip()},
    )
    goal = (result or {}).get("goal") if isinstance(result, dict) else None
    if as_json:
        _print_goal_row(target, goal or {}, as_json=True)
        return
    ch.success(f"Goal completed · {_esc(str((goal or {}).get('objective') or ''))[:80]}")
    ch.kv("Evidence", _esc(str((goal or {}).get("completionNote") or evidence))[:200])


@session_app.command("clear")
def goal_session_clear(
    session: str = typer.Argument(..., help="Session id (or unique prefix / exact name)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
) -> None:
    """Remove the goal from a session. Its injected rounds stay in history."""
    target = _resolve_session(session)
    goal = _session_goal_or_exit(target)
    if not yes and not typer.confirm(
        f"Clear the goal of session '{target.get('name') or target.get('id')}'?", default=False
    ):
        ch.info("Kept.")
        return
    _os_call("sessions:command", target.get("id"), {"type": "clearGoal"})
    ch.success(f"Cleared · {_esc(str(goal.get('objective') or ''))[:80]}")
