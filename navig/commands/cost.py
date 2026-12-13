"""
navig cost — LLM session cost reporting.

Commands:
  navig cost            Show current session cost summary.
  navig cost history    Show recent session cost history.
  navig cost clear      Clear session cost history.
"""

from __future__ import annotations

from typing import Annotated

import typer

from navig import console_helper as ch

cost_app = typer.Typer(
    name="cost",
    help="Show LLM token usage and USD cost for the current and past sessions.",
    no_args_is_help=False,
    invoke_without_command=True,
)


@cost_app.callback(invoke_without_command=True)
def cost_default(ctx: typer.Context) -> None:
    """Show current session cost summary (default sub-command)."""
    if ctx.invoked_subcommand is not None:
        return
    _show_current()


def _show_current() -> None:
    from navig.cost_tracker import get_session_tracker

    tracker = get_session_tracker()
    inp, out, crd = tracker.total_tokens()

    if inp == 0 and out == 0:
        ch.dim("No LLM calls recorded in this session.")
        return

    summary = tracker.format_summary()
    try:
        ch.console.print(summary)
    except Exception:  # noqa: BLE001
        typer.echo(summary)


def _rederive_cost(session) -> float | None:  # noqa: ANN001 - UsageSummary from cost_tracker
    """Price a stored session from its token counts using TODAY's table.

    A session recorded before its model had a price stores ``cost 0.0``. Re-deriving
    on read — never rewriting the file — is the difference between a meter that
    reports reality and one that reports the day it was written. Measured cost of
    not doing it: 43.4M MiMo tokens across two sessions showing $0.000000 when the
    real bill was ~$6.90.

    Returns ``None`` when the table still has no price for any model in the session,
    so an unknown model keeps reading $0 rather than a guess.
    """
    from navig.agent.usage_tracker import _lookup_price

    def tokens(usage, name: str) -> int:  # noqa: ANN001 - dict on disk, ModelUsage in memory
        if isinstance(usage, dict):
            return int(usage.get(name) or 0)
        return int(getattr(usage, name, 0) or 0)

    total = 0.0
    priced = False
    for model, usage in (getattr(session, "model_usage", None) or {}).items():
        # _lookup_price is per-MILLION (the audited table's unit); SessionCostTracker
        # stores per-1K internally. Divide by 1e6, not 1e3 — getting this wrong
        # over-reports by 1000x.
        price_in, price_out, price_cache, _cache_write = _lookup_price(model)
        if price_in or price_out or price_cache:
            priced = True
        total += (
            tokens(usage, "input_tokens") * price_in
            + tokens(usage, "output_tokens") * price_out
            + tokens(usage, "cache_read_tokens") * price_cache
        ) / 1_000_000.0
    return round(total, 6) if priced else None


@cost_app.command("history")
def cost_history(
    last: Annotated[
        int,
        typer.Option("--last", "-n", help="Number of past sessions to show."),
    ] = 10,
) -> None:
    """Show recent session cost history."""
    from navig.cost_tracker import SessionCostTracker

    sessions = SessionCostTracker.load_history(last_n=last)
    if not sessions:
        ch.dim("No session cost history found.")
        return

    rows = []
    rederived = 0
    for s in sessions:
        cost = s.total_cost_usd
        marker = ""
        if not cost:
            derived = _rederive_cost(s)
            if derived is not None and derived > 0:
                cost = derived
                marker = " *"
                rederived += 1
        rows.append((s, cost, marker))

    try:
        table = ch.Table(title=f"Session Cost History (last {len(rows)})")
        table.add_column("Session ID", style="cyan", no_wrap=True)
        table.add_column("Started", style="dim")
        table.add_column("In tokens", justify="right")
        table.add_column("Out tokens", justify="right")
        table.add_column("Cost (USD)", justify="right", style="green")

        for s, cost, marker in rows:
            table.add_row(
                s.session_id,
                s.started_at[:19].replace("T", " "),
                f"{s.total_input_tokens:,}",
                f"{s.total_output_tokens:,}",
                f"${cost:.6f}{marker}",
            )

        ch.console.print(table)
        if rederived:
            ch.dim(
                f"* {rederived} session(s) re-priced from the current table — they were "
                "recorded before their model had a price"
            )
    except Exception:  # noqa: BLE001
        # Plain-text fallback (Rich unavailable)
        for s, cost, marker in rows:
            typer.echo(
                f"{s.session_id}  {s.started_at[:19]}  "
                f"in={s.total_input_tokens}  out={s.total_output_tokens}  "
                f"${cost:.6f}{marker}"
            )


@cost_app.command("clear")
def cost_clear(
    ctx: typer.Context,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt."),
    ] = False,
) -> None:
    """Clear session cost history (irreversible)."""
    from navig.cost_tracker import SessionCostTracker

    auto_yes = yes or (ctx.obj or {}).get("yes", False)
    if not auto_yes:
        confirmed = typer.confirm("Clear all session cost history?", default=False)
        if not confirmed:
            ch.dim("Aborted.")
            raise typer.Exit(0)

    history_path = SessionCostTracker._history_path_static()
    if not history_path.exists():
        ch.dim("No history file found.")
        return

    try:
        history_path.unlink()
        ch.success(f"Session cost history cleared ({history_path})")
    except OSError as exc:
        ch.error(f"Failed to clear history: {exc}")
        raise typer.Exit(1) from exc
