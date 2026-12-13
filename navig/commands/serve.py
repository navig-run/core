"""``navig serve`` — point any OpenAI-shaped client at this machine.

    navig serve start              # 127.0.0.1:8788/v1
    navig serve token new --label kilo --budget 5
    navig serve info               # the exact settings for Kilo, opencode, Claude Code, curl

The facade answers only ``/v1/models`` and ``/v1/chat/completions``, only on loopback, only with
an ``nv_…`` scoped token. Everything else — which provider, which model, what it costs, whether
the budget allows it — is decided here, from the vault and the audited price table.
"""

from __future__ import annotations

import datetime
import json
import socket
from typing import Annotated

import typer

from navig import console_helper as ch
from navig.gateway.routes.openai import (
    SERVE_HOST,
    SERVE_PORT,
    ServeError,
    TokenStore,
    make_app,
    serve_dir,
)

serve_app = typer.Typer(
    name="serve",
    help="Expose a loopback OpenAI-compatible endpoint so other coding agents can use NAVIG's providers.",
    no_args_is_help=True,
)
token_app = typer.Typer(
    name="token",
    help="Mint, list and revoke the scoped tokens that `navig serve` accepts.",
    no_args_is_help=True,
)
serve_app.add_typer(token_app, name="token")


def _table(*columns: tuple[str, dict]):  # noqa: ANN202
    from rich.table import Table

    table = Table(box=None, show_header=True, padding=(0, 2), header_style="bold")
    for name, kw in columns:
        table.add_column(name, **kw)
    return table


def _port_open(port: int = SERVE_PORT) -> bool:
    try:
        with socket.create_connection((SERVE_HOST, port), timeout=0.4):
            return True
    except OSError:
        return False


def _store() -> TokenStore:
    return TokenStore()


@serve_app.command("start")
def serve_start(
    port: Annotated[int, typer.Option("--port", "-p", help="Loopback port (default 8788).")] = SERVE_PORT,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Do not print the banner.")] = False,
) -> None:
    """Run the endpoint in the foreground (Ctrl-C to stop)."""
    if port != SERVE_PORT:
        ch.warning(
            f"binding {port} instead of {SERVE_PORT} — clients configured for the documented "
            "port will not connect"
        )
    if _port_open(port):
        ch.error(f"port {port} is already in use — stop the other `navig serve` first")
        raise typer.Exit(1)

    store = _store()
    try:
        tokens = store.load()
    except ServeError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if not tokens:
        ch.warning("no tokens exist yet — nobody can connect until you mint one:")
        ch.info("  navig serve token new --label kilo --budget 5")

    if not quiet:
        ch.success(f"navig serve listening on http://{SERVE_HOST}:{port}/v1")
        ch.info(f"{len(tokens)} token(s) · state in {serve_dir()}")
        ch.info("Ctrl-C to stop")

    from aiohttp import web

    app = make_app(store=store)
    try:
        web.run_app(
            app,
            host=SERVE_HOST,
            port=port,
            print=lambda *a, **k: None,  # our own banner, not aiohttp's
            access_log=None,
        )
    except KeyboardInterrupt:  # pragma: no cover - interactive
        pass
    except OSError as exc:
        ch.error(f"cannot bind {SERVE_HOST}:{port} — {exc}")
        raise typer.Exit(1) from exc


@serve_app.command("status")
def serve_status(
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable result.")] = False,
) -> None:
    """Is it running, who can connect, and what has been spent."""
    try:
        tokens = _store().load()
    except ServeError as exc:
        if json_out:
            typer.echo(json.dumps({"error": str(exc)}))
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc

    running = _port_open()
    spent = round(sum(t.spent_usd for t in tokens.values()), 6)
    budget = round(sum(t.budget_usd for t in tokens.values()), 6)
    payload = {
        "running": running,
        "base_url": f"http://{SERVE_HOST}:{SERVE_PORT}/v1",
        "tokens": [
            {**t.to_public(), "label": t.label or "(unlabelled)"} for t in tokens.values()
        ],
        "spent_usd": spent,
        "budget_usd": budget,
        "state_dir": str(serve_dir()),
    }
    if json_out:
        typer.echo(json.dumps(payload, indent=2, default=str))
        return

    state = "[green]● listening[/green]" if running else "[dim]○ stopped[/dim]"
    table = _table(("Field", {"no_wrap": True}), ("Value", {}))
    table.add_row("endpoint", f"http://{SERVE_HOST}:{SERVE_PORT}/v1")
    table.add_row("state", state)
    table.add_row("tokens", str(len(tokens)))
    table.add_row("spent", f"${spent:.4f}" + (f" of ${budget:.2f}" if budget else " (no budget set)"))
    table.add_row("state dir", str(serve_dir()))
    ch.console.print(table)
    if not tokens:
        ch.info("mint one: navig serve token new --label kilo --budget 5")
    elif not running:
        ch.info("start it: navig serve start")


@token_app.command("new")
def token_new(
    label: Annotated[str, typer.Option("--label", "-l", help="What this token is for (a client name).")] = "",
    space: Annotated[str, typer.Option("--space", "-s", help="Space this token belongs to.")] = "",
    budget: Annotated[float, typer.Option("--budget", "-b", help="Spend cap in USD (0 = no cap).")] = 0.0,
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable result.")] = False,
) -> None:
    """Mint a scoped token. It is shown ONCE — only a hash-free copy is kept on disk."""
    record = _store().mint(label=label, space=space, budget_usd=budget)
    if json_out:
        typer.echo(json.dumps({"token": record.token, **record.to_public()}, indent=2, default=str))
        return
    ch.success("token minted")
    table = _table(("Field", {"no_wrap": True}), ("Value", {}))
    table.add_row("token", f"[bold]{record.token}[/bold]")
    table.add_row("label", label or "(unlabelled)")
    table.add_row("space", space or "(any)")
    table.add_row("budget", f"${budget:.2f}" if budget else "none (unlimited)")
    ch.console.print(table)
    ch.warning("copy it now — it is stored in plaintext in a 0600 file, and never printed again")
    ch.info(f"next: navig serve start   ·   settings: navig serve info")


@token_app.command("list")
def token_list(
    json_out: Annotated[bool, typer.Option("--json", help="Machine-readable result.")] = False,
) -> None:
    """List the scoped tokens (never the secrets)."""
    try:
        tokens = _store().load()
    except ServeError as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if json_out:
        typer.echo(json.dumps([t.to_public() for t in tokens.values()], indent=2, default=str))
        return
    if not tokens:
        ch.dim("no tokens — mint one with `navig serve token new --label kilo --budget 5`")
        return

    table = _table(
        ("Label", {"no_wrap": True}),
        ("Space", {"no_wrap": True}),
        ("Spent", {"justify": "right"}),
        ("Budget", {"justify": "right"}),
        ("Requests", {"justify": "right"}),
        ("Created", {"no_wrap": True}),
    )
    for record in tokens.values():
        created = record.created_at
        table.add_row(
            record.label or "[dim](unlabelled)[/dim]",
            record.space or "[dim]any[/dim]",
            f"${record.spent_usd:.4f}",
            f"${record.budget_usd:.2f}" if record.budget_usd else "[dim]none[/dim]",
            str(record.requests),
            datetime.datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M"),
        )
    ch.console.print(table)


@token_app.command("revoke")
def token_revoke(
    token: Annotated[str, typer.Argument(help="The full token string to revoke.")],
) -> None:
    """Revoke one token immediately."""
    if _store().revoke(token.strip()):
        ch.success("token revoked — requests using it now return 401")
    else:
        ch.error("no such token")
        raise typer.Exit(1)


@serve_app.command("info")
def serve_info() -> None:
    """The exact settings to paste into each client."""
    base = f"http://{SERVE_HOST}:{SERVE_PORT}/v1"
    ch.panel(
        f"[bold]Base URL[/bold]  {base}\n"
        "[bold]API key[/bold]   an `nv_…` token — `navig serve token new --label <client>`\n"
        "[bold]Model[/bold]     `provider:model`, e.g. `zai:glm-5.3-flash`, `deepseek:deepseek-flash`\n"
        "             a bare provider id (`zai`) uses that provider's catalog head\n"
        "[bold]Auth[/bold]      Authorization: Bearer <token>  ·  loopback peers only",
        title="navig serve",
    )
    table = _table(("Client", {"no_wrap": True}), ("Where the setting goes", {}))
    table.add_row("Kilo Code / Cline / Roo", "Provider: OpenAI Compatible → Base URL, API key, model")
    table.add_row("opencode", 'provider block: {"type":"openai","baseURL":"' + base + '","apiKey":"nv_…"}')
    table.add_row("crush / goose", "provider base_url + api_key in the config file")
    table.add_row("Continue / Aider", "apiBase / --openai-api-base, same values")
    table.add_row("Claude Code", "not this endpoint — use ANTHROPIC_BASE_URL per provider (/anthropic)")
    ch.console.print(table)
    ch.info("check it: curl -s -H 'Authorization: Bearer nv_…' " + base + "/models")


def main() -> None:  # pragma: no cover
    serve_app()
