"""MCP Management Commands"""

import re
from typing import Any

import typer

from navig import console_helper as ch


def _get_mcp_manager():
    """Lazily import and instantiate MCPManager to avoid startup cost."""
    from navig.mcp_manager import MCPManager  # noqa: PLC0415

    return MCPManager()


def search_mcp_cmd(query: str, options: dict[str, Any]):
    """Search MCP directory for servers."""
    mcp_manager = _get_mcp_manager()
    results = mcp_manager.search_directory(query)

    if not results:
        ch.warning(f"No MCP servers found matching: {query}")
        return

    # create_table takes COLUMN DICTS, not bare strings — passing strings made
    # it crash with "'str' object has no attribute 'get'", so `navig mcp search`
    # blew up the moment it found a result. (Nothing caught it because the only
    # caller was the legacy interactive shell.)
    table = ch.create_table(
        title=f"🔍 MCP Server Search Results: {query}",
        columns=[
            {"name": "Name", "style": "cyan"},
            {"name": "Type", "style": "magenta"},
            {"name": "Description"},
        ],
        show_header=True,
    )

    for server in results:
        table.add_row(server["name"], server["type"].upper(), server["description"])

    ch.print_table(table)
    ch.newline()
    ch.info("Install with: navig mcp install <name>")


def install_mcp_cmd(name: str, options: dict[str, Any]):
    """Install an MCP server."""
    if options.get("dry_run"):
        ch.dim(f"Would install MCP server: {name}")
        return

    mcp_manager = _get_mcp_manager()

    from navig import mcp_catalog  # noqa: PLC0415

    # An exact name only: installing "the first search hit" put a different
    # package on the machine than the one the operator named.
    server_info = mcp_catalog.get(name)
    if server_info is None:
        ch.error(f"MCP server '{name}' is not in the catalog")
        near = [e["name"] for e in mcp_catalog.search(name)]
        if near:
            ch.info(f"Did you mean: {', '.join(near)}")
        ch.info("List every server with: navig mcp search ''")
        raise typer.Exit(2)

    ok = mcp_manager.install_server(
        name=server_info["name"],
        package=server_info["package"],
        server_type=server_info["type"],
        module=server_info.get("module"),
        extra_args=server_info.get("args"),
        env=server_info.get("env"),
    )
    if not ok:
        raise typer.Exit(1)


def uninstall_mcp_cmd(name: str, options: dict[str, Any]):
    """Uninstall an MCP server."""
    if options.get("dry_run"):
        ch.dim(f"Would uninstall MCP server: {name}")
        return

    mcp_manager = _get_mcp_manager()

    if not options.get("yes"):
        # ch.confirm_action() does not exist — this raised AttributeError, so `remove`
        # crashed instead of asking. The helper is confirm_action().
        if not ch.confirm_action(f"Uninstall MCP server '{name}'?", default=False):
            ch.warning("Cancelled")
            return

    # Classify BEFORE uninstalling: uninstall_server() deletes the entry before it
    # saves, so a failed save would otherwise read as "not found" (2) instead of 1.
    failure_code = _exit_code_for(mcp_manager, name)
    if not mcp_manager.uninstall_server(name):
        raise typer.Exit(failure_code)


#: A flag (or KEY=value name) that carries secret material in the next/attached value.
_SECRET_ARG_RE = re.compile(
    r"(?i)(api[_-]?key|apikey|secret|token|password|passwd|credential"
    r"|private[_-]?key|access[_-]?key|auth|bearer)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
_MASK = "***"


def _redact_args(args: list[Any]) -> list[str]:
    """*args* with every secret value masked; flag names stay so the shape is readable.

    Covers ``--api-key VALUE``, ``--token=VALUE``, ``API_KEY=VALUE`` and a literal
    ``Bearer …`` header value. Over-masking a harmless value is fine; leaking one is not.
    """
    out: list[str] = []
    mask_next = False
    for raw in args:
        arg = str(raw)
        if mask_next and not arg.startswith("-"):
            out.append(_MASK)
            mask_next = False
            continue
        mask_next = False
        name, eq, _value = arg.partition("=")
        if eq and _SECRET_ARG_RE.search(name):
            out.append(f"{name}={_MASK}")
        elif arg.startswith("-") and _SECRET_ARG_RE.search(arg):
            out.append(arg)
            mask_next = True
        elif _BEARER_RE.search(arg):
            out.append(_BEARER_RE.sub(f"Bearer {_MASK}", arg))
        else:
            out.append(arg)
    return out


def _server_public_dict(server) -> dict[str, Any]:
    """A secret-free, machine-readable view of a configured MCP server.

    Deliberately omits `running`/`pid`: an MCP server's process is spawned by the
    CLIENT that uses it (an editor, the agent), so from a one-shot CLI `is_running()`
    is always False — reporting it would be a lie, not a status (see `list_mcp_cmd`).
    And it exposes only the env KEY NAMES, never the values — server `env` routinely
    holds API keys (BRAVE_API_KEY, …); secrets never leave via `--json`.
    """
    cfg = server.config
    out: dict[str, Any] = {
        "name": server.name,
        "enabled": server.is_enabled(),
        "type": cfg.get("type"),
        "command": cfg.get("command"),
    }
    if cfg.get("package"):
        out["package"] = cfg["package"]
    if cfg.get("args"):
        out["args"] = _redact_args(list(cfg["args"]))  # credentials are often passed as flags
    env = cfg.get("env") or {}
    if env:
        out["env_keys"] = sorted(env.keys())  # names only — never values
    return out


def list_mcp_cmd(options: dict[str, Any]):
    """List installed MCP servers."""
    mcp_manager = _get_mcp_manager()

    servers = mcp_manager.list_servers()

    if options.get("json"):
        import json

        ch.raw_print(json.dumps([_server_public_dict(s) for s in servers], indent=2))
        return

    if not servers:
        ch.warning("No MCP servers installed")
        ch.dim("Search and install servers with: navig mcp search <query>")
        return

    if options.get("plain"):
        # Plain text output - one server per line for scripting
        for server in servers:
            ch.raw_print(server.name)
        return

    # No "Running" column: an MCP server's process is spawned by the CLIENT that
    # uses it (an editor, the NAVIG agent), not by this CLI — and `is_running()`
    # only knows about a process THIS process started, so from a one-shot command
    # it is always "No". A column that can never say Yes is a lie, not a status.
    table = ch.create_table(
        title="📦 Installed MCP Servers",
        columns=[
            {"name": "Name", "style": "cyan"},
            {"name": "Type", "style": "magenta"},
            {"name": "Status"},
            {"name": "Package", "style": "dim"},
        ],
        show_header=True,
    )

    for server in servers:
        status = (
            ch.status_text("Enabled", "success")
            if server.is_enabled()
            else ch.status_text("Disabled", "dim")
        )
        table.add_row(
            server.name,
            server.config.get("type", "unknown").upper(),
            status,
            server.config.get("package") or server.config.get("command", "—"),
        )

    ch.print_table(table)
    enabled = sum(1 for s in servers if s.is_enabled())
    ch.dim(
        f"{enabled}/{len(servers)} enabled · enable one with navig mcp enable <name>"
        if enabled < len(servers)
        else f"{len(servers)} configured · all enabled"
    )


def _exit_code_for(mcp_manager, name: str) -> int:
    """2 when the server does not exist, 1 when the operation itself failed.

    The manager signals both with a single False, but the two are different classes and
    the repo already draws that line: "not found" is usage (2), an operation that failed
    is 1. `test_info_unknown_server_is_reported_not_crashed` pins it for `info`.
    """
    return 2 if name not in getattr(mcp_manager, "servers", {}) else 1


def enable_mcp_cmd(name: str, options: dict[str, Any]):
    """Enable an MCP server."""
    if options.get("dry_run"):
        ch.dim(f"Would enable MCP server: {name}")
        return

    mcp_manager = _get_mcp_manager()
    # enable_server() prints its own "not found" / save-failure message and returns False.
    # Discarding it exited 0: `navig mcp enable nosuchserver` printed "x MCP server
    # 'nosuchserver' not found" and reported success to the shell, so `navig mcp enable X
    # && <next step>` ran the next step against a server that was never enabled.
    # `info` was already fixed this way; these three were left behind.
    if not mcp_manager.enable_server(name):
        raise typer.Exit(_exit_code_for(mcp_manager, name))


def disable_mcp_cmd(name: str, options: dict[str, Any]):
    """Disable an MCP server."""
    if options.get("dry_run"):
        ch.dim(f"Would disable MCP server: {name}")
        return

    mcp_manager = _get_mcp_manager()
    if not mcp_manager.disable_server(name):   # same shape as enable, same exit-0 bug
        raise typer.Exit(_exit_code_for(mcp_manager, name))


def status_mcp_cmd(name: str, options: dict[str, Any]):
    """Show detailed MCP server status."""
    mcp_manager = _get_mcp_manager()

    server = mcp_manager.get_server(name)
    if not server:
        if options.get("json"):
            ch.raw_print("null")  # parseable "no such server" for scripts
        else:
            ch.error(f"MCP server '{name}' not found")
        # The `null` is still printed first — a script can read either signal, but the
        # exit code must not say "here is the status you asked for".
        raise typer.Exit(2)

    if options.get("json"):
        import json

        ch.raw_print(json.dumps(_server_public_dict(server), indent=2))
        return

    status = server.get_status()

    ch.header(f"MCP Server: {status['name']}")

    # State line — enabled/disabled at a glance (glyph + colour), mirrors the hub
    # (`navig store`) aesthetic. We only surface "running" when it is affirmatively
    # true: the server's process is spawned by the CLIENT (an editor, the agent),
    # so from this one-shot CLI `is_running()` is always False — printing
    # "○ not running" unconditionally asserts a state we cannot actually know, the
    # same lie `list` refuses to show.
    state = "[green]✓ enabled[/green]" if status["enabled"] else "[dim]○ disabled[/dim]"
    if status["running"]:
        state += f"  ·  [green]● running[/green] [dim](pid {status['pid']})[/dim]"
    ch.console.print(f"  {state}")

    from rich.table import Table

    t = Table(box=None, show_header=False, padding=(0, 2))
    t.add_column("field", style="dim", no_wrap=True)
    t.add_column("value")
    t.add_row("type", str(status["type"]).upper())
    t.add_row("command", str(status["command"]))
    if server.config.get("package"):
        t.add_row("package", str(server.config["package"]))
    ch.console.print(t)

    if not status["enabled"]:
        ch.dim(f"\n  enable → navig mcp enable {status['name']}")
