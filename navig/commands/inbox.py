"""
CLI commands for the Inbox Router Agent.

Provides three commands:
  navig inbox process-current <file>  — process a single inbox file
  navig inbox process-all             — process all inbox .md files
  navig inbox dry-run                 — preview routing without writing

All commands use the InboxRouterAgent and execute_plan from
navig.agents.inbox_router.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import typer

from navig.commands.plans import _find_project_root
from navig.platform.paths import resolve_user_path

logger = logging.getLogger("navig.commands.inbox")

inbox_app = typer.Typer(
    name="inbox",
    help="Inbox Router — classify and route .navig/plans/inbox/ files",
    invoke_without_command=True,
    no_args_is_help=False,
)


@inbox_app.callback()
def _inbox_callback(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        import os as _os  # noqa: PLC0415

        if _os.environ.get("NAVIG_LAUNCHER", "fuzzy") == "legacy":
            print(ctx.get_help())
            raise typer.Exit()
        from navig.cli.launcher import smart_launch  # noqa: PLC0415

        smart_launch("inbox", inbox_app)


@inbox_app.command("promote")
def inbox_promote(
    ref: str = typer.Argument(..., help="Inbox event id, 'path:<abs>', or a file path"),
    to: str = typer.Option("roadmap", "--to", help="Target tier: roadmap | deferred | after-mvp"),
    space: str = typer.Option("", "--space", help="Target space (default: active space)"),
    summary: str = typer.Option("", "--summary", help="Override the summarized bullet text"),
    json_output: bool = typer.Option(False, "--json", help="Emit the result as JSON"),
) -> None:
    """Promote an inbox item up the plan tiers — never deletes; appends a bullet
    to the active space's ROADMAP.md / DEV_PLAN.md and records a wiki note."""
    from navig.inbox.promotion import promote as _promote

    if not space:
        try:
            from navig.commands.space import get_active_space

            space = get_active_space()
        except Exception:  # noqa: BLE001
            from navig.spaces.resolver import get_default_space

            space = get_default_space()

    res = _promote(
        ref,
        to_tier=to,
        space=space or None,
        summary=summary or None,
        project_root=_find_project_root(Path.cwd()),
    )

    if json_output:
        print(json.dumps(res, indent=2))
        return

    from navig import console_helper as ch

    if res.get("ok"):
        ch.success(f"Promoted → {res['to_tier']}: {res['summary']}")
        ch.dim(f"  {res['plan_file']}  ({res['section']})")
        if res.get("wiki_record"):
            ch.dim(f"  wiki: {res['wiki_record']}")
    else:
        ch.error(res.get("error") or "promotion failed")
        raise typer.Exit(1)


def _print_plan(plan: dict, verbose: bool = False) -> None:
    """Pretty-print a single plan result."""
    source = Path(plan.get("source_file", "?")).name
    ctype = plan.get("content_type", "?")
    confidence = plan.get("confidence", "?")
    target = plan.get("target_path") or "(stays in inbox)"
    space = plan.get("space") or "life"
    space_source = plan.get("space_source") or "default"
    rationale = plan.get("rationale", "")

    status_icon = {
        "task_roadmap": "[PLAN]",
        "brief": "[BRIEF]",
        "wiki_knowledge": "[WIKI]",
        "memory_log": "[MEM]",
        "other": "[?]",
    }.get(ctype, "[?]")

    typer.echo(f"  {status_icon} {source}")
    typer.echo(f"    Type: {ctype}  Confidence: {confidence}")
    typer.echo(f"    Space: {space}  Source: {space_source}")
    typer.echo(f"    Target: {target}")
    if rationale:
        typer.echo(f"    Rationale: {rationale}")
    if plan.get("error"):
        typer.secho(f"    Error: {plan['error']}", fg=typer.colors.RED)
    typer.echo("")


def _print_execution_result(result: dict) -> None:
    """Pretty-print an execution result."""
    status = result.get("status", "?")
    source = Path(result.get("source", "?")).name

    colors = {
        "written": typer.colors.GREEN,
        "dry_run": typer.colors.YELLOW,
        "kept_in_inbox": typer.colors.CYAN,
        "error": typer.colors.RED,
        "skipped": typer.colors.WHITE,
    }
    color = colors.get(status, typer.colors.WHITE)

    typer.secho(f"  [{status.upper()}] {source}", fg=color)
    if result.get("target"):
        typer.echo(f"    -> {result['target']}")
    if result.get("would_write"):
        typer.echo(f"    -> (would write) {result['would_write']}")
    if result.get("source_moved"):
        typer.echo(f"    Source moved to: {result['source_moved']}")
    if result.get("reason"):
        typer.echo(f"    Reason: {result['reason']}")
    if result.get("error"):
        typer.secho(f"    Error: {result['error']}", fg=typer.colors.RED)


@inbox_app.command("process-current")
def process_current(
    file: str = typer.Argument(..., help="Path to a single inbox .md file"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Use heuristic only (no LLM)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
    no_move: bool = typer.Option(False, "--no-move", help="Don't move source after routing"),
    space: str | None = typer.Option(
        None,
        "--space",
        help="Manual space tag override (wins over frontmatter/classifier)",
    ),
    backend: str = typer.Option(
        "cli_llm", "--backend", "-b", help="Backend caller (cli_llm or vscode_copilot)"
    ),
) -> None:
    """Process a single inbox file — classify, transform, and route."""
    from navig.agents.inbox_router import InboxRouterAgent, execute_plan

    file_path = resolve_user_path(file).resolve()
    if not file_path.exists():
        typer.secho(f"File not found: {file}", fg=typer.colors.RED)
        raise typer.Exit(1)

    project_root = _find_project_root()
    agent = InboxRouterAgent(project_root, use_llm=not no_llm, backend=backend)

    typer.echo(f"Processing: {file_path.name}")
    plan = agent.process_single(file_path, dry_run=dry_run, manual_space=space)

    if json_output:
        typer.echo(json.dumps(plan, indent=2, default=str))
        return

    _print_plan(plan)

    if not dry_run and not plan.get("error"):
        result = execute_plan(project_root, plan, dry_run=False, move_source=not no_move)
        _print_execution_result(result)
    elif dry_run:
        result = execute_plan(project_root, plan, dry_run=True)
        _print_execution_result(result)


@inbox_app.command("process-all")
def process_all(
    no_llm: bool = typer.Option(False, "--no-llm", help="Use heuristic only (no LLM)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
    no_move: bool = typer.Option(False, "--no-move", help="Don't move source after routing"),
    space: str | None = typer.Option(
        None,
        "--space",
        help="Manual space tag override applied to all files",
    ),
    backend: str = typer.Option(
        "cli_llm", "--backend", "-b", help="Backend caller (cli_llm or vscode_copilot)"
    ),
) -> None:
    """Process ALL .md files in .navig/plans/inbox/."""
    from navig.agents.inbox_router import (
        InboxRouterAgent,
        execute_plan,
        list_inbox_files,
    )

    project_root = _find_project_root()
    files = list_inbox_files(project_root)

    if not files:
        typer.secho("No inbox files found in .navig/plans/inbox/", fg=typer.colors.YELLOW)
        raise typer.Exit(0)

    typer.echo(f"Found {len(files)} inbox file(s)\n")

    agent = InboxRouterAgent(project_root, use_llm=not no_llm, backend=backend)
    plans = agent.process_batch(files, dry_run=dry_run, manual_space=space)

    if json_output:
        typer.echo(json.dumps(plans, indent=2, default=str))
        return

    results = []
    for plan in plans:
        _print_plan(plan)
        if not dry_run and not plan.get("error"):
            result = execute_plan(project_root, plan, dry_run=False, move_source=not no_move)
        else:
            result = execute_plan(project_root, plan, dry_run=True)
        results.append(result)
        _print_execution_result(result)

    # Summary
    written = sum(1 for r in results if r.get("status") == "written")
    kept = sum(1 for r in results if r.get("status") == "kept_in_inbox")
    errors = sum(1 for r in results if r.get("status") == "error")
    typer.echo(f"\nSummary: {written} routed, {kept} kept in inbox, {errors} errors")


@inbox_app.command("dry-run")
def dry_run(
    no_llm: bool = typer.Option(False, "--no-llm", help="Use heuristic only (no LLM)"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
    space: str | None = typer.Option(
        None,
        "--space",
        help="Manual space tag override applied to all files",
    ),
    backend: str = typer.Option(
        "cli_llm", "--backend", "-b", help="Backend caller (cli_llm or vscode_copilot)"
    ),
) -> None:
    """Preview routing for all inbox files (no files written or moved)."""
    from navig.agents.inbox_router import (
        InboxRouterAgent,
        execute_plan,
        list_inbox_files,
    )

    project_root = _find_project_root()
    files = list_inbox_files(project_root)

    if not files:
        typer.secho("No inbox files found in .navig/plans/inbox/", fg=typer.colors.YELLOW)
        raise typer.Exit(0)

    typer.echo(f"Dry-run preview for {len(files)} inbox file(s)\n")

    agent = InboxRouterAgent(project_root, use_llm=not no_llm, backend=backend)
    plans = agent.process_batch(files, dry_run=True, manual_space=space)

    if json_output:
        typer.echo(json.dumps(plans, indent=2, default=str))
        return

    for plan in plans:
        _print_plan(plan, verbose=True)
        result = execute_plan(project_root, plan, dry_run=True)
        _print_execution_result(result)

    # Summary
    types_count = {}
    for p in plans:
        ct = p.get("content_type", "other")
        types_count[ct] = types_count.get(ct, 0) + 1
    typer.echo("\nClassification summary:")
    for ct, count in sorted(types_count.items()):
        typer.echo(f"  {ct}: {count}")


@inbox_app.command("filter")
def filter_cmd(
    path: str | None = typer.Option(
        None,
        "--path",
        "-p",
        help="Project root (default: auto-detected from cwd)",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview only — no files written"),
    watch: bool = typer.Option(
        False, "--watch", "-w", help="Keep running and re-filter on changes"
    ),
    interval: float = typer.Option(5.0, "--interval", "-i", help="Watch interval in seconds"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
) -> None:
    """Filter and normalize all .navig/**/*.md files in-place.

    Adds missing YAML frontmatter, normalizes heading structure, and writes
    each file back.  Files inside .navig/plans/inbox/ are always skipped —
    they are router inputs, not processed documents.

    \b
    Examples:
      navig inbox filter
      navig inbox filter --dry-run
      navig inbox filter --watch --interval 10
    """
    from navig.agents.filtering_engine import FilteringEngine

    project_root = resolve_user_path(path).resolve() if path else _find_project_root()

    if not (project_root / ".navig").is_dir():
        typer.secho(
            f"No .navig/ directory found at {project_root}",
            fg=typer.colors.RED,
        )
        raise typer.Exit(1)

    engine = FilteringEngine(project_root)

    if watch:
        typer.secho(
            f"Watching .navig/ under {project_root} (interval={interval}s) — Ctrl+C to stop",
            fg=typer.colors.CYAN,
        )
        try:
            engine.start_watch(interval_secs=interval, dry_run=dry_run)
        except KeyboardInterrupt:
            typer.echo("\nWatch stopped.")
        return

    # Single-pass scan. Narration must never interleave with the JSON payload:
    # stdout in --json mode belongs to the document alone.
    if not json_output:
        typer.echo(f"Filtering .navig/ under {project_root} {'[dry-run]' if dry_run else ''}\n")
    results = engine.scan_and_filter(dry_run=dry_run)

    if json_output:
        from navig.console_helper import emit_json

        emit_json(
            [
                {
                    "path": str(r.path),
                    "changed": r.changed,
                    "would_change": r.would_change,
                    "skipped": r.skipped,
                    "error": r.error,
                    "rules_applied": r.rules_applied,
                }
                for r in results
            ]
        )
        return

    if not results:
        typer.secho("All files are already clean — nothing to do.", fg=typer.colors.GREEN)
        return

    changed = 0
    would_change = 0
    errors = 0

    for r in results:
        name = r.path.name
        if r.error:
            typer.secho(f"  [ERROR] {name}: {r.error}", fg=typer.colors.RED)
            errors += 1
        elif r.changed:
            typer.secho(f"  [UPDATED] {name}  rules={r.rules_applied}", fg=typer.colors.GREEN)
            changed += 1
        elif r.would_change:
            typer.secho(
                f"  [WOULD UPDATE] {name}  rules={r.rules_applied}",
                fg=typer.colors.YELLOW,
            )
            would_change += 1

    if dry_run:
        typer.echo(f"\nDry-run: {would_change} would be updated, {errors} errors.")
    else:
        typer.echo(f"\nDone: {changed} updated, {errors} errors.")


@inbox_app.command("watch")
def watch_cmd(
    path: str | None = typer.Option(
        None,
        "--path",
        "-p",
        help="Project root (default: auto-detected from cwd)",
    ),
    interval: float = typer.Option(5.0, "--interval", "-i", help="Poll interval in seconds"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Detect and report changes only"),
) -> None:
    """Watch .navig/**/*.md for changes and re-filter automatically.

    Alias for: navig inbox filter --watch

    \b
    Examples:
      navig inbox watch
      navig inbox watch --interval 10 --dry-run
    """
    from navig.agents.filtering_engine import FilteringEngine

    project_root = resolve_user_path(path).resolve() if path else _find_project_root()

    if not (project_root / ".navig").is_dir():
        typer.secho(
            f"No .navig/ directory found at {project_root}",
            fg=typer.colors.RED,
        )
        raise typer.Exit(1)

    engine = FilteringEngine(project_root)
    typer.secho(
        f"Watching .navig/ under {project_root} (interval={interval}s) — Ctrl+C to stop",
        fg=typer.colors.CYAN,
    )
    try:
        engine.start_watch(interval_secs=interval, dry_run=dry_run)
    except KeyboardInterrupt:
        typer.echo("\nWatch stopped.")


@inbox_app.command("stats")
def stats_cmd(
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
) -> None:
    """Show routing summary statistics from the inbox SQLite store."""
    from navig.inbox.store import InboxStore

    store = InboxStore()
    data = store.stats()

    if json_output:
        typer.echo(json.dumps(data, indent=2))
        return

    total = data.get("total_events", 0)
    by_status = data.get("by_status", {})
    by_category = data.get("by_category", {})

    typer.secho("Inbox Statistics", fg=typer.colors.CYAN, bold=True)
    typer.echo(f"  Total events  : {total}")
    typer.echo("")
    typer.secho("  By status:", fg=typer.colors.WHITE)
    for status, count in sorted(by_status.items()):
        color = typer.colors.GREEN if status == "routed" else typer.colors.YELLOW
        typer.secho(f"    {status:<12} {count}", fg=color)
    typer.echo("")
    typer.secho("  By category:", fg=typer.colors.WHITE)
    for category, count in sorted(by_category.items(), key=lambda x: -x[1]):
        typer.echo(f"    {category:<26} {count}")


@inbox_app.command("add")
def add_url_cmd(
    url: str = typer.Argument(..., help="URL to fetch, classify, and route"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Use BM25 classifier only"),
    mode: str = typer.Option("copy", "--mode", "-m", help="Route mode: copy | move | link"),
    space: str | None = typer.Option(
        None,
        "--space",
        help="Manual space tag for this intake item",
    ),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
) -> None:
    """Fetch a URL, classify it, and route it into the wiki inbox.

    \b
    Examples:
      navig inbox add https://example.com/article
      navig inbox add https://arxiv.org/abs/2401.00001 --mode move
    """
    import hashlib
    import re
    import time
    import urllib.error
    import urllib.request

    from navig.inbox.classifier import Classifier
    from navig.inbox.router import InboxRouter, RouteMode
    from navig.inbox.store import InboxEvent, InboxStore, RoutingDecision
    from navig.spaces import normalize_space_name

    typer.echo(f"Fetching: {url}")

    # Fetch content
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "NAVIG/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(204800)  # cap at 200 KB
            content = raw.decode("utf-8", errors="replace")
    except Exception as exc:
        typer.secho(f"Fetch failed: {exc}", fg=typer.colors.RED)
        raise typer.Exit(1) from exc

    # Derive a filename from URL
    path_part = url.rstrip("/").split("/")[-1] or "index"
    path_part = re.sub(r"[^a-zA-Z0-9_-]", "_", path_part)
    filename = f"{path_part}.md"

    # Strip HTML tags for classification
    text = re.sub(r"<[^>]+>", " ", content)
    text = re.sub(r"\s+", " ", text).strip()

    # Classify
    classifier = Classifier(use_llm=not no_llm)
    result = classifier.classify(text, filename=filename, extra_context=url)

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "url": url,
                    "filename": filename,
                    "category": result.category,
                    "confidence": result.confidence,
                    "method": result.method,
                },
                indent=2,
            )
        )
        if dry_run:
            return

    typer.echo(f"  Category  : {result.category}")
    typer.echo(f"  Confidence: {result.confidence:.2%}  ({result.method})")

    # Build markdown content
    selected_space = normalize_space_name(space)
    md = (
        f"---\n"
        f"space: {selected_space}\n"
        f"tags: [{selected_space}]\n"
        f"source: {url}\n"
        f"fetched_at: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
        f"category: {result.category}\n"
        f"confidence: {result.confidence}\n"
        f"---\n\n"
        f"# {path_part}\n\n"
        f"Source: {url}\n\n"
        f"{text[:8000]}\n"
    )

    # Route
    project_root = _find_project_root()
    router_mode = RouteMode(mode) if mode in ("copy", "move", "link") else RouteMode.COPY
    router = InboxRouter(project_root=project_root, mode=router_mode)
    route_result = router.route_url(url, md, filename, result, dry_run=dry_run)

    if json_output:
        typer.echo(
            json.dumps(
                {
                    "route_status": route_result.status,
                    "destination": route_result.destination,
                    "result_path": route_result.result_path,
                },
                indent=2,
            )
        )
        return

    if route_result.status == "routed":
        dest = route_result.result_path or route_result.destination
        if dry_run:
            typer.secho(f"  [dry-run] Would write → {dest}", fg=typer.colors.YELLOW)
        else:
            typer.secho(f"  ✓ Routed  → {dest}", fg=typer.colors.GREEN)
            # Persist to store
            store = InboxStore()
            event = InboxEvent(
                source_path=url,
                source_type="url",
                filename=filename,
                size_bytes=len(md.encode()),
                content_hash=hashlib.sha256(md.encode()).hexdigest()[:16],
                status="routed",
            )
            event_id = store.insert_event(event)
            decision = RoutingDecision(
                event_id=event_id,
                category=result.category,
                confidence=result.confidence,
                mode=mode,
                destination=route_result.destination or "",
                result_path=route_result.result_path,
                executed=True,
                classifier=result.method,
            )
            store.insert_decision(decision)
    else:
        typer.secho(
            f"  {route_result.status}: {route_result.error or 'no destination'}",
            fg=typer.colors.YELLOW,
        )


def _capture_refusal(exc: Exception, json_output: bool) -> None:
    """One failure shape for the capture verbs: a stable code, the reason, candidates."""
    from navig import console_helper as ch
    from navig.brain.client import BrainUnavailable

    code = exc.reason if isinstance(exc, BrainUnavailable) else getattr(exc, "code", "invalid")
    candidates = list(getattr(exc, "candidates", []) or [])
    if json_output:
        ch.emit_json({"ok": False, "code": code, "error": str(exc), "candidates": candidates})
    else:
        ch.error(str(exc), f"did you mean: {', '.join(candidates)}" if candidates else None)
    raise typer.Exit(1) from exc


def _capture_call(op: str, args: dict, json_output: bool) -> dict:
    from navig.brain.client import BrainUnavailable
    from navig.inbox.capture_v1 import CaptureError
    from navig.inbox.capture_write import CaptureRefused, submit

    try:
        return submit(op, args)
    except (BrainUnavailable, CaptureRefused, CaptureError) as exc:
        _capture_refusal(exc, json_output)
    except OSError as exc:
        _capture_refusal(CaptureRefused(f"the note was not written: {exc}", code="write_failed"),
                         json_output)
    raise typer.Exit(1)  # unreachable: _capture_refusal always exits


@inbox_app.command("capture")
def capture_cmd(
    text: str | None = typer.Argument(None, help="The note's text; omit it with --stdin"),
    stdin: bool = typer.Option(False, "--stdin", help="Read the text from standard input (UTF-8)"),
    title: str = typer.Option("", "--title", help="Note title (default: its first words)"),
    space: str = typer.Option("", "--space", help="Space to file it in (default: the private inbox)"),
    capture_id: str = typer.Option("", "--id", help="Stable id: repeating it never writes a second note"),
    hint: str = typer.Option("note", "--hint", help="auto | idea | decision | note | prompt | term | table"),
    language: str = typer.Option("", "--language", help="Language the note was spoken or written in"),
    client: str = typer.Option("cli", "--client", help="What is writing the note"),
    device: str = typer.Option("", "--device", help="Device the note came from"),
    captured_at: str = typer.Option("", "--at", help="ISO 8601 time it was captured (default: now)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Resolve the Space and validate; write nothing"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
) -> None:
    """Save a note to the inbox once, on the machine that holds your notes.

    A named Space must exist: an unknown or ambiguous name is refused with candidates, never
    filed somewhere else. On a machine linked to a Brain the note is written on the Brain.

    \b
    Examples:
      navig inbox capture "Late-night stream idea" --space schema --hint idea
      navig inbox capture --stdin --id turn-0001-abcd --json < note.txt
    """
    import sys

    from navig import console_helper as ch
    from navig.inbox.capture_write import CaptureRefused

    if stdin == (text is not None):
        _capture_refusal(CaptureRefused("give the text as an argument or with --stdin", code="invalid"),
                         json_output)
    content = (sys.stdin.buffer.read().decode("utf-8", "replace") if stdin else text or "").strip()
    if not content:
        _capture_refusal(CaptureRefused("the note is empty", code="invalid"), json_output)
    words = " ".join(content.split())
    capture = {
        "kind": "selection", "content": content, "hint": hint, "id": capture_id or None,
        "title": title or (words if len(words) <= 72 else f"{words[:71].rstrip()}…"),
        "client": {"id": client}, "meta": {"language": language, "device": device},
        "captured_at": captured_at or None,
    }
    result = _capture_call("add", {"capture": capture, "space": space, "dry_run": dry_run}, json_output)
    saved = result.get("status") != "undone"
    if json_output:
        ch.emit_json({"ok": saved, **result})
    elif dry_run:
        ch.info(f"Would write to {result['dest']} on {result['stored_on']}")
    elif not saved:
        ch.warning("That note was undone earlier, so it was not written again.")
    else:
        where = result.get("space") or "the private inbox"
        ch.success(f"{'Already saved' if result.get('duplicate') else 'Saved'} to {where}",
                   f"{result['id']} · {result['path']} ({result['stored_on']})")
        ch.dim(f"  undo: navig inbox capture-undo {result['id']}")
    if not saved:
        raise typer.Exit(1)


@inbox_app.command("capture-show")
def capture_show_cmd(
    capture_id: str = typer.Argument(..., help="The note's id"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
) -> None:
    """Read one captured note back by its id."""
    from navig import console_helper as ch

    result = _capture_call("show", {"id": capture_id}, json_output)
    if json_output:
        ch.emit_json({"ok": bool(result.get("found")), **result})
    elif result.get("found"):
        ch.info(f"{result['path']} ({result['stored_on']})")
        typer.echo(result["content"])
    else:
        ch.error(f"no note with the id '{capture_id}' is in an inbox",
                 f"its last known state is '{result['status']}'" if result.get("status") else None)
    if not result.get("found"):
        raise typer.Exit(1)


@inbox_app.command("capture-undo")
def capture_undo_cmd(
    capture_id: str = typer.Argument(..., help="The note's id"),
    client: str = typer.Option("", "--client", help="Undo only if this client wrote the note"),
    json_output: bool = typer.Option(False, "--json", help="Output raw JSON"),
) -> None:
    """Take a captured note out of the inbox; the file is kept in `inbox-undone`."""
    from navig import console_helper as ch

    result = _capture_call("undo", {"id": capture_id, "client": client}, json_output)
    if json_output:
        ch.emit_json({"ok": True, **result})
    else:
        ch.success("Note removed from the inbox", str(result.get("kept_at") or "it was already undone"))


@inbox_app.command("ui")
def ui_cmd(
    path: str | None = typer.Option(
        None, "--path", "-p", help="Project root (default: auto-detected)"
    ),
    no_llm: bool = typer.Option(False, "--no-llm", help="BM25 only, no LLM"),
    mode: str = typer.Option("copy", "--mode", "-m", help="Route mode: copy | move | link"),
) -> None:
    """Interactive TUI review panel — inspect inbox files and approve routing.

    Shows each pending file with its classification result. Press:
      [y] Route now   [n] Keep in inbox   [q] Quit   [?] Details
    """
    from navig.inbox.classifier import Classifier
    from navig.inbox.router import InboxRouter, RouteMode
    from navig.inbox.store import InboxEvent, InboxStore, RoutingDecision

    project_root = resolve_user_path(path).resolve() if path else _find_project_root()
    inbox_dir = project_root / ".navig" / "wiki" / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)

    files = [f for f in inbox_dir.iterdir() if f.is_file() and not f.name.startswith(".")]
    if not files:
        # Also check global inbox
        # `data_dir()/inbox` is the canonical global inbox (navig/inbox/watcher.py writes
        # it there). This imported a nonexistent `navig_data_dir`, so the try always failed
        # and it silently read `config_dir()/inbox` — the wrong directory, missing every
        # file the watcher dropped in the data dir.
        try:
            from navig.platform.paths import config_dir
            from navig.platform.paths import data_dir as navig_data_dir

            global_inbox = navig_data_dir() / "inbox"
        except Exception:
            global_inbox = config_dir() / "inbox"
        if global_inbox.is_dir():
            files += [
                f for f in global_inbox.iterdir() if f.is_file() and not f.name.startswith(".")
            ]

    if not files:
        typer.secho("No inbox files found.", fg=typer.colors.YELLOW)
        return

    classifier = Classifier(use_llm=not no_llm)
    router_mode = RouteMode(mode) if mode in ("copy", "move", "link") else RouteMode.COPY
    router = InboxRouter(project_root=project_root, mode=router_mode)
    store = InboxStore()

    typer.secho(
        f"NAVIG Inbox Review  ({len(files)} file(s))  [y=route  n=skip  q=quit  ?=details]",
        fg=typer.colors.CYAN,
        bold=True,
    )
    typer.echo("")

    routed = skipped = 0
    for i, f in enumerate(files, 1):
        content = ""
        try:
            content = f.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical
        result = classifier.classify(content, filename=f.name)

        typer.secho(f"[{i}/{len(files)}] {f.name}", fg=typer.colors.WHITE, bold=True)
        typer.echo(f"  Category  : {result.category}")
        typer.echo(f"  Confidence: {result.confidence:.2%}  ({result.method})")
        typer.echo(f"  Space     : {result.category}")

        while True:
            choice = typer.prompt("  → route? [y/n/q/?]", default="y").strip().lower()
            if choice == "?":
                typer.echo(f"  Explanation: {result.explanation}")
                if result.alternatives:
                    typer.echo("  Alternatives:")
                    for alt_cat, alt_score in result.alternatives:
                        typer.echo(f"    {alt_cat}: {alt_score:.4f}")
                continue
            break

        if choice == "q":
            typer.echo("Quit.")
            break
        elif choice == "y":
            route_result = router.route(f, result, dry_run=False)
            if route_result.status == "routed":
                typer.secho(f"  ✓ → {route_result.result_path}", fg=typer.colors.GREEN)
                routed += 1
                # Persist
                import hashlib

                event = InboxEvent(
                    source_path=str(f),
                    source_type="file",
                    filename=f.name,
                    size_bytes=f.stat().st_size,
                    content_hash=hashlib.sha256(content.encode()).hexdigest()[:16],
                    status="routed",
                )
                event_id = store.insert_event(event)
                decision = RoutingDecision(
                    event_id=event_id,
                    category=result.category,
                    confidence=result.confidence,
                    mode=router_mode.value,
                    destination=route_result.destination or "",
                    result_path=route_result.result_path,
                    executed=True,
                    classifier=result.method,
                )
                store.insert_decision(decision)
            else:
                typer.secho(
                    f"  ✗ {route_result.status}: {route_result.error}",
                    fg=typer.colors.RED,
                )
        else:
            typer.secho("  Kept in inbox.", fg=typer.colors.YELLOW)
            skipped += 1
        typer.echo("")

    typer.secho(f"Done. {routed} routed, {skipped} kept.", fg=typer.colors.CYAN)


@inbox_app.command("reroute")
def reroute_cmd(
    space: str | None = typer.Option(
        None,
        "--space",
        "-s",
        help=(
            "Path to a space root containing .navig/inbox/ "
            "(default: auto-detect from cwd by walking up until .navig/ found)"
        ),
    ),
    confirm: bool = typer.Option(
        False,
        "--confirm",
        help="Execute redirects. Without this flag the command is always a dry-run.",
    ),
    log_file: str | None = typer.Option(
        None,
        "--log",
        help="Write per-file JSON-lines results to this file (appended).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Print results as JSON to stdout."),
    mode: str = typer.Option("move", "--mode", "-m", help="Dispatch mode: move | copy | link"),
) -> None:
    """Re-evaluate routes.yaml exclude rules and redirect misplaced inbox files.

    Reads the ``exclude:`` block from the space's routes.yaml, scores every
    file in the inbox against it, and for each match finds the best sibling
    space (scored against each sibling's channel keywords).

    Dry-run by default — pass --confirm to execute actual moves/copies.

    \b
    Examples:
      navig inbox reroute --space D:/spaces/human --confirm
      navig inbox reroute                          # dry-run from cwd
      navig inbox reroute --mode copy --log out.jsonl
    """
    import json as _json  # noqa: PLC0415

    from navig.inbox.router import RouteMode  # noqa: PLC0415
    from navig.inbox.routes_loader import load  # noqa: PLC0415
    from navig.inbox.space_scorer import (  # noqa: PLC0415
        check_exclude_rules,
        extract_terms,
        find_best_destination,
    )

    # ── Resolve space root ────────────────────────────────────
    if space:
        space_root = resolve_user_path(space).resolve()
    else:
        # Walk up from cwd until we find a directory that contains .navig/
        cwd = Path.cwd()
        candidate = cwd
        while True:
            if (candidate / ".navig").is_dir():
                space_root = candidate
                break
            parent = candidate.parent
            if parent == candidate:
                typer.secho(
                    "Could not find a .navig/ directory in cwd or any parent. "
                    "Use --space to specify the space root explicitly.",
                    fg=typer.colors.RED,
                )
                raise typer.Exit(1)
            candidate = parent

    inbox_dir = space_root / ".navig" / "inbox"
    if not inbox_dir.is_dir():
        typer.secho(f"No .navig/inbox/ found at {space_root}", fg=typer.colors.RED)
        raise typer.Exit(1)

    config = load(space_root)
    if config is None or not config.exclude:
        typer.secho(
            f"No routes.yaml with exclude rules found for space at {space_root}.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(0)

    spaces_root = config.spaces_root or space_root.parent
    is_dry = not confirm

    try:
        route_mode = RouteMode(mode)
    except ValueError:
        typer.secho(f"Invalid mode '{mode}'. Choose: move, copy, link", fg=typer.colors.RED)
        raise typer.Exit(1) from None

    # ── Scan inbox files ──────────────────────────────────────
    inbox_files: list[Path] = []
    for item in sorted(inbox_dir.rglob("*")):
        if item.is_file() and item.suffix not in {".redirected", ".bak"}:
            # Skip the routes.yaml itself and README files
            if item.name in {"routes.yaml", "README.md"}:
                continue
            inbox_files.append(item)

    if not inbox_files:
        typer.secho("Inbox is empty — nothing to reroute.", fg=typer.colors.CYAN)
        raise typer.Exit(0)

    typer.echo(
        f"Space: {space_root}\n"
        f"Inbox: {inbox_dir}\n"
        f"Files: {len(inbox_files)}\n"
        f"Mode:  {'DRY-RUN (pass --confirm to execute)' if is_dry else 'EXECUTE'}\n"
    )

    # ── Process each file ─────────────────────────────────────
    results: list[dict] = []
    redirected = skipped = errors = 0

    log_handle = None
    if log_file:
        try:
            log_handle = open(log_file, "a", encoding="utf-8")  # noqa: SIM115
        except OSError as exc:
            typer.secho(f"Cannot open log file {log_file}: {exc}", fg=typer.colors.YELLOW)

    for f in inbox_files:
        entry: dict = {"file": str(f), "status": "ok"}
        try:
            raw_text = f.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            entry["status"] = "error"
            entry["error"] = f"read error: {exc}"
            errors += 1
            _emit(entry, log_handle, json_output)
            results.append(entry)
            continue

        terms = extract_terms(raw_text)
        rule = check_exclude_rules(terms, config) if terms else None

        if rule is None:
            entry["status"] = "kept"
            entry["reason"] = "no exclude rule matched"
            _emit(entry, log_handle, json_output)
            results.append(entry)
            continue

        dest_inbox = find_best_destination(terms, space_root, spaces_root, text=raw_text)
        if dest_inbox is None:
            entry["status"] = "no_destination"
            entry["reason"] = "exclude rule matched but no suitable sibling space found"
            entry["rule_keywords"] = rule.keywords[:6]
            typer.secho(
                f"  [NO DEST] {f.name} — exclude rule matched but no sibling scored high enough",
                fg=typer.colors.YELLOW,
            )
            _emit(entry, log_handle, json_output)
            results.append(entry)
            continue

        dest_file = dest_inbox / f.name
        entry["would_redirect_to"] = str(dest_file)
        entry["rule_keywords"] = rule.keywords[:6]
        entry["terms_sample"] = terms[:10]

        if is_dry:
            entry["status"] = "redirect_dry_run"
            typer.secho(
                f"  [DRY-RUN] {f.name}",
                fg=typer.colors.YELLOW,
                nl=False,
            )
            typer.echo(f" → {dest_inbox.parent.name}/{dest_inbox.name}/{f.name}")
            redirected += 1
        else:
            # Execute redirect
            if dest_file.exists():
                if rule.on_conflict == "skip":
                    entry["status"] = "skipped"
                    entry["reason"] = "destination exists and on_conflict=skip"
                    skipped += 1
                    typer.secho(f"  [SKIP] {f.name} — destination exists", fg=typer.colors.WHITE)
                    _emit(entry, log_handle, json_output)
                    results.append(entry)
                    continue
                elif rule.on_conflict == "rename":
                    from navig.inbox.router import _unique_path  # noqa: PLC0415
                    dest_file = _unique_path(dest_file)
                # "overwrite" falls through

            try:
                dest_inbox.mkdir(parents=True, exist_ok=True)
                if route_mode == RouteMode.COPY:
                    import shutil as _shutil  # noqa: PLC0415
                    _shutil.copy2(str(f), str(dest_file))
                elif route_mode == RouteMode.MOVE:
                    import shutil as _shutil  # noqa: PLC0415
                    _shutil.move(str(f), str(dest_file))
                elif route_mode == RouteMode.LINK:
                    if dest_file.exists() or dest_file.is_symlink():
                        dest_file.unlink()
                    try:
                        dest_file.symlink_to(f.resolve())
                    except (NotImplementedError, OSError):
                        import shutil as _shutil  # noqa: PLC0415
                        _shutil.copy2(str(f), str(dest_file))

                # Write traceability sidecar
                sidecar = dest_file.with_suffix(dest_file.suffix + ".redirected")
                from navig.core.yaml_io import atomic_write_text

                atomic_write_text(
                    sidecar,
                    f"redirected_from: {f}\nrule_keywords: {rule.keywords[:6]}\n",
                )

                entry["status"] = "redirected"
                entry["result_path"] = str(dest_file)
                typer.secho(
                    f"  [MOVED] {f.name} → {dest_file}",
                    fg=typer.colors.GREEN,
                )
                redirected += 1
            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = str(exc)
                errors += 1
                typer.secho(
                    f"  [ERROR] {f.name}: {exc}",
                    fg=typer.colors.RED,
                )

        _emit(entry, log_handle, json_output)
        results.append(entry)

    if log_handle:
        log_handle.close()

    # ── Summary ───────────────────────────────────────────────
    kept = sum(1 for r in results if r["status"] == "kept")
    typer.echo(
        f"\n{'─' * 50}\n"
        f"  {'Would redirect' if is_dry else 'Redirected'}: {redirected}\n"
        f"  Kept in space:  {kept}\n"
        f"  Skipped:        {skipped}\n"
        f"  Errors:         {errors}\n"
        f"{'─' * 50}"
    )
    if is_dry and redirected:
        typer.secho(
            "\nRe-run with --confirm to execute the redirects.",
            fg=typer.colors.YELLOW,
        )

    if json_output:
        typer.echo(_json.dumps(results, indent=2, default=str))


def _emit(entry: dict, log_handle, json_output: bool) -> None:
    """Write a result entry to the log file if provided. Stdout JSON is handled separately."""
    import json as _json  # noqa: PLC0415

    if log_handle:
        try:
            log_handle.write(_json.dumps(entry, default=str) + "\n")
            log_handle.flush()
        except Exception:
            pass


# ── Telegram tap-triage ─────────────────────────────────────
#
# `navig inbox` is the engine; this sub-app is the switch and the dry-run. The
# card itself lives in navig/telegram/telegram_triage.py and is posted by the
# gateway the moment a file lands in Telegram.

tg_app = typer.Typer(
    name="tg",
    help="Telegram tap-triage — auto-file a file you send the bot, ask when unsure.",
    no_args_is_help=True,
)
inbox_app.add_typer(tg_app, name="tg")

_CONFIG_PREFIX = "telegram.triage"


def _inbox_store():
    from navig.inbox.store import InboxStore  # noqa: PLC0415

    return InboxStore()


def _set_config(key: str, value: object) -> None:
    from navig.config import get_config_manager  # noqa: PLC0415

    get_config_manager().set_global(f"{_CONFIG_PREFIX}.{key}", value)


@tg_app.command("on")
def tg_on(
    space: str = typer.Option("", "--space", "-s", help="Space to file into (default: active space)"),
    min_confidence: float = typer.Option(
        0.85, "--min-confidence", help="Auto-file only above this confidence (0–1)"
    ),
    no_auto: bool = typer.Option(False, "--no-auto", help="Never file alone — always ask"),
    chat: list[int] = typer.Option([], "--chat", help="Restrict to these chat ids (repeatable)"),
) -> None:
    """Turn the Telegram triage inbox on, bound to one space.

    Send the bot a file after this and it answers with a card: auto-filed when the
    answer is confident, one tap when it is not.

    \b
    Examples:
      navig inbox tg on
      navig inbox tg on --space grabnite --min-confidence 0.9
      navig inbox tg on --no-auto
    """
    from navig import console_helper as ch  # noqa: PLC0415
    from navig.inbox import triage as triage_core  # noqa: PLC0415
    from navig.inbox.destinations import list_destinations  # noqa: PLC0415

    if not 0.0 <= min_confidence <= 1.0:
        ch.error("--min-confidence must be between 0.0 and 1.0")
        raise typer.Exit(1)
    try:
        name, root = triage_core.resolve_space_target(space or None)
    except triage_core.TriageError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc

    destinations = list_destinations(root, space=name)
    if not destinations:
        ch.error(f"No destinations found in {root} — nothing to file into.")
        raise typer.Exit(1)

    _set_config("enabled", True)
    _set_config("space", name)
    _set_config("auto_file", not no_auto)
    _set_config("min_confidence", round(float(min_confidence), 2))
    if chat:
        _set_config("chat_ids", [int(value) for value in chat])

    ch.success(f"Telegram triage inbox ON → {name} ({root})")
    ch.dim(
        f"  auto-file {'OFF — always asks' if no_auto else f'above {min_confidence:.0%}'}"
        f" · {len(destinations)} destinations"
    )
    _print_destinations(destinations)
    ch.info("Send the bot a file in Telegram — the card is the confirmation.")
    ch.dim("  uses the Telegram catalog to download + OCR the file (on by default)")
    ch.dim("  caption tags pick the place: #inbox #grabnite #branding")
    ch.dim("  no tags → the decision model picks the folder and asks when unsure")
    ch.dim("  dry-run a local file: navig inbox tg test <file>")
    ch.dim("  switch the buttons off: navig telegram extensions disable inbox")


@tg_app.command("off")
def tg_off() -> None:
    """Stop posting triage cards. Nothing already filed is touched."""
    from navig import console_helper as ch  # noqa: PLC0415

    _set_config("enabled", False)
    ch.success("Telegram triage inbox OFF")
    ch.dim("  filed files and triage records are untouched")


@tg_app.command("status")
def tg_status(
    json_output: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Show the switch, the target space, its destinations and recent items."""
    from navig import console_helper as ch  # noqa: PLC0415
    from navig.inbox import triage as triage_core  # noqa: PLC0415

    settings = triage_core.settings_from_config()
    data: dict = {"settings": settings.as_dict()}
    destinations = []
    try:
        name, root = triage_core.resolve_space_target(settings.space or None)
        destinations = triage_core.space_destinations(root, space=name)
        data["space"] = {"name": name, "root": str(root), "knobs": triage_core.space_knobs(root)}
        data["destinations"] = [d.as_dict() for d in destinations]
    except triage_core.TriageError as exc:
        data["space_error"] = str(exc)

    items = _inbox_store().list_triage(limit=200)
    counts: dict[str, int] = {}
    for item in items:
        counts[item.status] = counts.get(item.status, 0) + 1
    data["counts"] = counts
    data["recent"] = [triage_core.item_summary(i) for i in items[:10]]
    data["backends"] = _backends(settings)
    if json_output:
        ch.emit_json(data)
        return

    ch.console.print(
        f"[bold]Telegram triage[/bold] "
        f"{'[green]● on[/green]' if settings.enabled else '[dim]○ off[/dim]'}"
    )
    space = data.get("space")
    if space:
        ch.dim(f"  space       {space['name']}  ({space['root']})")
    elif data.get("space_error"):
        ch.warning(f"  space       {data['space_error']}")
    ch.dim(
        f"  auto-file   {'on' if settings.auto_file else 'off'} · gate {settings.min_confidence:.0%}"
        f" · margin {settings.margin:.0%} · llm {'on' if settings.use_llm else 'off'}"
    )
    ch.dim(f"  chats       {', '.join(str(c) for c in settings.chat_ids) or 'any authorised chat'}")
    ch.dim(f"  backends    {data['backends']}")
    ch.dim(
        "  items       "
        + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) if counts else "none yet")
    )
    if destinations:
        _print_destinations(destinations)
    if items:
        ch.console.print()
        ch.console.print(_items_table(items[:10]))
    if not settings.enabled:
        ch.info("Turn it on: navig inbox tg on")


@tg_app.command("pending")
def tg_pending(
    status: str = typer.Option("", "--status", help="Filter: pending | filed | kept | undone | error"),
    limit: int = typer.Option(30, "--limit", "-n", help="How many rows"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """List recent triage items (newest first)."""
    from navig import console_helper as ch  # noqa: PLC0415
    from navig.inbox import triage as triage_core  # noqa: PLC0415

    items = _inbox_store().list_triage(status=status or None, limit=max(1, limit))
    if json_output:
        ch.emit_json([triage_core.item_summary(i) for i in items])
        return
    if not items:
        ch.info("No triage items yet." if not status else f"No {status} items.")
        return
    ch.console.print(_items_table(items))
    ch.dim("  undo one: navig inbox tg undo <id>")


@tg_app.command("undo")
def tg_undo(
    item_id: int = typer.Argument(..., help="Triage item id (see: navig inbox tg pending)"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Reverse a filing: remove the copy and its sidecar. Never touches Telegram."""
    from navig import console_helper as ch  # noqa: PLC0415
    from navig.inbox import triage as triage_core  # noqa: PLC0415

    try:
        result = triage_core.undo_item(item_id, _inbox_store())
    except triage_core.TriageError as exc:
        if json_output:
            ch.emit_json({"ok": False, "error": str(exc)})
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc
    if json_output:
        ch.emit_json(result)
        return
    ch.success(f"Undone #{item_id} — copy removed from {result.get('destination') or '?'}")
    for path in result.get("removed", []):
        ch.dim(f"  {path}")


@tg_app.command("test")
def tg_test(
    file: str = typer.Argument(..., help="Local file to classify (nothing is filed without --confirm)"),
    space: str = typer.Option("", "--space", "-s", help="Default space when no #space tag is given"),
    caption: str = typer.Option(
        "", "--caption", "-c", help='Simulate the Telegram caption, e.g. "#inbox #grabnite #branding"'
    ),
    into: str = typer.Option("", "--into", help="Destination kind to use instead of the proposal"),
    confirm: bool = typer.Option(False, "--confirm", help="Actually file it (copies the file)"),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip the decision model and LLM"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON"),
) -> None:
    """Dry-run the whole triage decision on a local file — no Telegram needed.

    This is the fastest way to tune the gate and the taxonomy: the same evidence,
    the same classifier and the same auto-file verdict the gateway would use.

    \b
    Examples:
      navig inbox tg test .\\logo.png --space grabnite
      navig inbox tg test C:\\tmp\\invoice.pdf --confirm
    """
    import mimetypes  # noqa: PLC0415
    from dataclasses import replace  # noqa: PLC0415

    from navig import console_helper as ch  # noqa: PLC0415
    from navig.inbox import triage as triage_core  # noqa: PLC0415

    path = resolve_user_path(file).resolve()
    if not path.is_file():
        ch.error(f"File not found: {file}")
        raise typer.Exit(1)

    settings = triage_core.settings_from_config()
    if no_llm:
        settings = replace(settings, use_llm=False)
    caption_text = caption or ""
    intent = triage_core.resolve_tag_intent(caption_text)
    if intent.space is not None:
        name, root = intent.space
    else:
        try:
            name, root = triage_core.resolve_space_target(space or settings.space or None)
        except triage_core.TriageError as exc:
            ch.error(str(exc))
            raise typer.Exit(1) from exc
    destinations = triage_core.space_destinations(root, space=name)

    ctx = triage_core.SourceContext(
        filename=path.name,
        source_path=str(path),
        size=path.stat().st_size,
        mime=mimetypes.guess_type(str(path))[0] or "",
        caption=caption_text,
    )
    try:
        from navig.inbox.extract import extract  # noqa: PLC0415

        text = (extract(path).text or "").strip()
        if text:
            ctx = replace(ctx, ocr=text[: triage_core.TEXT_CAP])
    except Exception:  # noqa: BLE001 — filename-only classification is still a real answer
        pass

    proposal, verdict = triage_core.decide_with_intent(
        ctx, settings, destinations, triage_core.space_knobs(root), intent
    )
    chosen = (into or proposal.kind).strip()
    if chosen != triage_core.KEEP and not any(d.kind == chosen for d in destinations):
        ch.error(
            f"Unknown destination {chosen!r}. Available: "
            + ", ".join(d.kind for d in destinations)
        )
        raise typer.Exit(1)

    report: dict = {
        "file": str(path),
        "space": name,
        "space_root": str(root),
        "space_source": "tag" if intent.space is not None else "default",
        "tags": list(intent.tags),
        "media_class": ctx.media_class,
        "proposal": proposal.as_dict(),
        "verdict": {"auto": verdict.auto, "why": verdict.why},
        "chosen": chosen,
        "confirmed": bool(confirm),
        "filed": None,
    }
    if confirm:
        store = _inbox_store()
        item = triage_core.record_item(ctx, space=name, proposal=proposal, store=store)
        if chosen == triage_core.KEEP:
            triage_core.keep_item(item.id or 0, store)
            report["filed"] = {"kept": True}
        else:
            destination = triage_core.get_destination(destinations, chosen)
            if destination is None:  # validated above; explicit for the type checker
                ch.error(f"Unknown destination {chosen!r}.")
                raise typer.Exit(1)
            result = triage_core.file_item(
                ctx, destination, store=store, item_id=item.id or 0, proposal=proposal
            )
            report["filed"] = result.as_dict()
        report["item_id"] = item.id

    if json_output:
        ch.emit_json(report)
        return

    ch.console.print(
        f"[bold]{path.name}[/bold] · {_human_size(path.stat().st_size)} · {ctx.media_class}"
    )
    ch.dim(f"  space      {name}  ({root})")
    if intent.tags:
        source = "tag" if intent.space is not None else "default"
        tag_line = " ".join(f"#{tag}" for tag in intent.tags)
        ch.dim(f"  tags       {tag_line}  (space from {source})")
    ch.console.print(
        f"  proposal   [bold]{proposal.kind}[/bold]  {proposal.confidence:.0%} · {proposal.method}"
    )
    if proposal.reason:
        ch.dim(f"             {proposal.reason}")
    if proposal.alternatives:
        ch.dim(
            "  runners-up "
            + ", ".join(f"{kind} ({score:g})" for kind, score in proposal.alternatives)
        )
    style = "green" if verdict.auto else "yellow"
    ch.console.print(
        f"  verdict    [{style}]{'AUTO-FILE' if verdict.auto else 'ASK'}[/{style}] · {verdict.why}"
    )
    ch.dim(f"  would file {chosen}")

    filed = report.get("filed")
    if isinstance(filed, dict) and filed.get("ok"):
        ch.success(f"Filed → {filed.get('path')}")
        if filed.get("sidecar"):
            ch.dim(f"  provenance {filed.get('sidecar')}")
        ch.dim(f"  undo: navig inbox tg undo {report.get('item_id')}")
    elif isinstance(filed, dict) and filed.get("kept"):
        ch.info("Kept — nothing filed.")
    elif isinstance(filed, dict) and filed.get("error"):
        ch.error(f"File failed: {filed['error']}")
        raise typer.Exit(1)
    else:
        ch.info("Dry run — nothing written. Add --confirm to file it.")


# ── Shared rendering for the tg sub-app ─────────────────────


def _print_destinations(destinations) -> None:
    from navig import console_helper as ch  # noqa: PLC0415
    from navig.console_helper import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Kind", no_wrap=True)
    table.add_column("Folder", no_wrap=True)
    table.add_column("What goes here")
    for dest in destinations:
        marker = "" if dest.exists else " [dim](new)[/dim]"
        table.add_row(dest.kind, dest.relpath + marker, dest.description)
    ch.console.print(table)


def _items_table(items):
    from navig.console_helper import Table  # noqa: PLC0415

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Id", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("File", no_wrap=True)
    table.add_column("Destination", no_wrap=True)
    table.add_column("Where it landed")
    colours = {
        "filed": "green",
        "kept": "cyan",
        "pending": "yellow",
        "undone": "dim",
        "error": "red",
    }
    for item in items:
        colour = colours.get(item.status, "white")
        landed = (item.result_path or "")[:64] or "—"
        if item.status == "undone" and item.result_path:
            landed = f"{landed[:52]} [dim](removed)[/dim]"
        table.add_row(
            str(item.id),
            f"[{colour}]{item.status}[/{colour}]",
            (item.filename or "?")[:34],
            item.destination or item.kind or "—",
            landed,
        )
    return table


def _backends(settings) -> str:
    parts = ["heuristic (always asks)"]
    try:
        from navig.agent import decide  # noqa: PLC0415
        from navig.inbox import triage as triage_core  # noqa: PLC0415

        state = "on" if decide.is_active("inbox_sort") else "off"
        if triage_core.llm_paused():
            state += " (llm paused after a failed call)"
        parts.insert(0, f"decision model {state}")
    except Exception:  # noqa: BLE001
        parts.insert(0, "decision model ?")
    parts.insert(1, f"llm {'on' if settings.use_llm else 'off'}")
    return " · ".join(parts)


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{size} B"