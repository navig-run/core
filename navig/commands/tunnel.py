"""
Tunnel Management Commands

Encrypted channels. NAVIG's preferred method.
"""

from typing import Any

from navig import console_helper as ch
from navig.config import get_config_manager
from navig.tunnel import TunnelManager

config_manager = get_config_manager()
tunnel_manager = TunnelManager(config_manager)


def start_tunnel(options: dict[str, Any]):
    """Start SSH tunnel for active server."""
    from navig.cli.recovery import require_active_server
    server_name = require_active_server(options, config_manager)

    if options.get("verbose"):
        ch.dim(f"Starting tunnel for: {server_name}")

    try:
        tunnel_info = tunnel_manager.start_tunnel(server_name)

        if not options.get("quiet"):
            ch.success("✓ Encrypted channel established")
            ch.info(f"  Server: {tunnel_info['server']}")
            ch.info(f"  Local Port: 127.0.0.1:{tunnel_info['local_port']}")
            ch.info(f"  PID: {tunnel_info['pid']}")
            ch.dim("The void sees nothing.")

    except Exception as e:
        ch.error(f"✗ Tunnel collapsed: {e}")
        ch.info("")
        ch.info("Recovery steps:")
        ch.info("  1. Check tunnel status: navig tunnel show")
        ch.info("  2. Restart tunnel: navig tunnel run")
        ch.info("  3. Check for zombie processes: ps aux | grep ssh")
        ch.info("  4. Verify SSH connection: ssh user@host 'echo test'")
        ch.info("  5. Check SSH server logs: navig logs show sshd")
        if options.get("verbose"):
            import traceback

            ch.raw_print(traceback.format_exc())
        raise typer.Exit(1)


def stop_tunnel(options: dict[str, Any]):
    """Stop SSH tunnel."""
    from navig.cli.recovery import require_active_server
    server_name = require_active_server(options, config_manager)

    try:
        success = tunnel_manager.stop_tunnel(server_name)

        if success:
            if not options.get("quiet"):
                ch.success("Connection severed")
        else:
            ch.warning("No tunnel was running")

    except Exception as e:
        ch.error(f"Error: {e}")
        raise typer.Exit(1)


def restart_tunnel(options: dict[str, Any]):
    """Restart tunnel."""
    from navig.cli.recovery import require_active_server
    server_name = require_active_server(options, config_manager)

    try:
        ch.info("Restarting tunnel...")
        tunnel_info = tunnel_manager.restart_tunnel(server_name)

        if not options.get("quiet"):
            ch.success("Tunnel reestablished")
            ch.info(f"  Local Port: 127.0.0.1:{tunnel_info['local_port']}")

    except Exception as e:
        ch.error(f"Error: {e}")
        raise typer.Exit(1)


def show_tunnel_status(options: dict[str, Any]):
    """Show tunnel status."""
    from navig.cli.recovery import require_active_server
    server_name = require_active_server(options, config_manager)

    tunnel_info = tunnel_manager.get_tunnel_status(server_name)

    if options.get("json"):
        import json

        ch.raw_print(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "command": "tunnel.show",
                    "success": True,
                    "server": server_name,
                    "running": bool(tunnel_info),
                    "tunnel": tunnel_info,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    if options.get("raw") or options.get("plain"):
        # Plain text output for scripting
        ch.raw_print("running" if tunnel_info else "stopped")
        return

    if not tunnel_info:
        ch.warning(f"No tunnel running for: {server_name}")
        return

    # Use console_helper's print_tunnel_status function
    ch.print_tunnel_status(tunnel_info, server_name)

    # Test connection
    if tunnel_manager._test_port(tunnel_info["local_port"]):
        ch.success("Port is accessible")
    else:
        ch.error("Port test failed")
        raise typer.Exit(1)


def auto_tunnel(options: dict[str, Any]):
    """
    Check tunnel health and auto-recover if needed.

    This command verifies the tunnel is healthy and attempts recovery if not.
    For programmatic auto tunnel management, use TunnelManager.auto_tunnel() context manager.
    """
    from navig.cli.recovery import require_active_server  # noqa: PLC0415
    server_name = require_active_server(options, config_manager)

    # Check health
    health = tunnel_manager.check_tunnel_health(server_name)

    if health["is_healthy"]:
        ch.success("Tunnel is healthy")
        if not options.get("quiet"):
            ch.info(f"  Server: {server_name}")
            ch.info(f"  Port: 127.0.0.1:{health['tunnel_info']['local_port']}")
            ch.info(f"  PID: {health['tunnel_info']['pid']}")
        return

    # Unhealthy - attempt recovery
    ch.warning(f"Tunnel health issues detected: {', '.join(health['issues'])}")
    ch.info("Attempting automatic recovery...")

    result = tunnel_manager.recover_tunnel(server_name)

    if result["recovered"]:
        ch.success("✓ Tunnel recovered successfully")
        if not options.get("quiet"):
            info = result["tunnel_info"]
            ch.info(f"  Port: 127.0.0.1:{info['local_port']}")
            ch.info(f"  PID: {info['pid']}")
    else:
        ch.error(f"✗ Recovery failed: {result['message']}")
        ch.info("Try manually restarting: navig tunnel run")
        raise typer.Exit(1)


# ============================================================================
# TYPER SUB-APP — extracted from navig/cli/__init__.py
# ============================================================================

import typer  # noqa: E402

from navig.cli._callbacks import show_subcommand_help  # noqa: E402

tunnel_app = typer.Typer(
    help="Manage SSH tunnels",
    invoke_without_command=True,
    no_args_is_help=False,
)


@tunnel_app.callback()
def tunnel_callback(ctx: typer.Context):
    """Tunnel management - run without subcommand for help."""
    # Nine sibling modules already do this. The root `navig` callback ensures the dict,
    # so through the real CLI this is a no-op; it matters when the sub-app is reached
    # directly (a test, a programmatic invoke), where `ctx.obj[...]` would otherwise
    # die with "'NoneType' object does not support item assignment" — a crash that is
    # also non-zero, so an exit-code assertion can pass for entirely the wrong reason.
    ctx.ensure_object(dict)
    if ctx.invoked_subcommand is None:
        show_subcommand_help("tunnel", ctx)
        raise typer.Exit()


@tunnel_app.command("run")
def tunnel_run(ctx: typer.Context):
    """Start SSH tunnel for active server (canonical command)."""
    start_tunnel(ctx.obj)


@tunnel_app.command("remove")
def tunnel_remove(ctx: typer.Context):
    """Stop and remove SSH tunnel (canonical command)."""
    stop_tunnel(ctx.obj)


@tunnel_app.command("update")
def tunnel_update(ctx: typer.Context):
    """Restart tunnel (canonical command)."""
    restart_tunnel(ctx.obj)


@tunnel_app.command("show")
def tunnel_show(
    ctx: typer.Context,
    plain: bool = typer.Option(False, "--plain", help="Output plain text for scripting"),
    json: bool = typer.Option(False, "--json", help="Output JSON"),
):
    """Show tunnel status (canonical command)."""
    ctx.obj["plain"] = plain
    if json:
        ctx.obj["json"] = True
    show_tunnel_status(ctx.obj)


@tunnel_app.command("auto")
def tunnel_auto(ctx: typer.Context):
    """Auto-start tunnel if needed, auto-stop when done."""
    auto_tunnel(ctx.obj)
