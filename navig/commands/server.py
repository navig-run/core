"""
Server Management Commands

NAVIG tracks every asset. Every server. Every operation.
"""

from typing import Any

import typer

from navig import console_helper as ch
from navig.config import get_config_manager

config_manager = get_config_manager()

# Seconds for docker restart/stop operations via server command.
_DOCKER_OP_TIMEOUT: int = 10


def list_servers(options: dict[str, Any]):
    """List all configured servers."""
    servers = config_manager.list_servers()
    active_server = config_manager.get_active_server()
    default_server = config_manager.global_config.get("default_server")

    if not servers:
        ch.warning("No servers configured", "Use 'navig host add <name>' to add one.")
        return

    if options.get("raw"):
        for server in servers:
            ch.raw_print(server)
        return

    # Create rich table
    table = ch.create_table(
        title="Configured Servers",
        columns=[
            {"name": "Name", "style": "cyan"},
            {"name": "Host", "style": "green"},
            {"name": "User", "style": "blue"},
            {"name": "Status", "style": "yellow"},
        ],
    )

    for server in servers:
        try:
            config = config_manager.load_server_config(server)
            status_icons = []
            if server == active_server:
                status_icons.append("✓ Active")
            if server == default_server:
                status_icons.append("★ Default")

            table.add_row(
                server,
                config.get("host", "N/A"),
                config.get("user", "N/A"),
                " | ".join(status_icons) if status_icons else "",
            )
        except Exception as e:
            table.add_row(server, "ERROR", "", ch.status_text(str(e), False))

    ch.print_table(table)


def remove_server(name: str, options: dict[str, Any]):
    """Remove server configuration."""
    if not config_manager.server_exists(name):
        ch.error(f"Server '{name}' not found.")
        raise typer.Exit(2)

    if not options.get("yes"):
        if not ch.confirm_action(f"Are you sure you want to remove server '{name}'?"):
            ch.warning("Cancelled.")
            return

    # Clear the global pointer only when IT names this server — a stale pointer would make a
    # re-added same-name server silently re-activate. server == host (get/set_active_server
    # delegate to host), so the pointer lives in active_host_file — NOT the dead active_server.txt
    # this used to unlink, which nothing ever wrote. Read the file rather than
    # get_active_server(): that resolves env / project-local config first, so a server active
    # only in this project would delete a pointer naming a different one. Mirrors remove_host.
    try:
        pointer = config_manager.active_host_file.read_text(encoding="utf-8").strip()
    except OSError:
        pointer = ""

    config_manager.delete_server_config(name)

    if pointer == name:
        config_manager.active_host_file.unlink(missing_ok=True)

    ch.success(f"Server '{name}' removed.")


from navig.cli import deprecation_warning

server_app = typer.Typer(
    help="[DEPRECATED: Use 'navig host'] Server operations",
    invoke_without_command=True,
    no_args_is_help=False,
)


@server_app.callback()
def server_callback(ctx: typer.Context):
    """Server management - DEPRECATED, use 'navig host'."""
    # Nine sibling modules already do this. The root `navig` callback ensures the dict,
    # so through the real CLI this is a no-op; it matters when the sub-app is reached
    # directly (a test, a programmatic invoke), where `ctx.obj[...]` would otherwise
    # die with "'NoneType' object does not support item assignment" — a crash that is
    # also non-zero, so an exit-code assertion can pass for entirely the wrong reason.
    ctx.ensure_object(dict)
    deprecation_warning("navig server", "navig host")
    if ctx.invoked_subcommand is None:
        import os as _os  # noqa: PLC0415

        if _os.environ.get("NAVIG_LAUNCHER", "fuzzy") == "legacy":
            from navig.commands.interactive import launch_web_menu  # noqa: PLC0415

            launch_web_menu()
            raise typer.Exit()
        from navig.cli.launcher import smart_launch  # noqa: PLC0415

        smart_launch("server", server_app)


@server_app.command("list")
def server_list(
    ctx: typer.Context,
    vhosts: bool = typer.Option(False, "--vhosts", help="List virtual hosts"),
    containers: bool = typer.Option(False, "--containers", help="List Docker containers"),
    all: bool = typer.Option(False, "--all", "-a", help="Show all (including stopped)"),
    filter: str | None = typer.Option(None, "--filter", "-f", help="Filter by name"),
    hestia_users: bool = typer.Option(False, "--hestia-users", help="List HestiaCP users"),
    hestia_domains: bool = typer.Option(False, "--hestia-domains", help="List HestiaCP domains"),
    plain: bool = typer.Option(False, "--plain", help="Plain output for scripting"),
):
    """List server resources (vhosts, containers, etc.)."""
    if vhosts:
        from navig.commands.webserver import list_vhosts

        list_vhosts(ctx.obj)
    elif containers:
        from navig.commands.docker import docker_ps

        docker_ps(ctx.obj, all=all, filter=filter, format="table")
    elif hestia_users:
        from navig.commands.hestia import list_users_cmd

        ctx.obj["plain"] = plain
        list_users_cmd(ctx.obj)
    elif hestia_domains:
        from navig.commands.hestia import list_domains_cmd

        ctx.obj["plain"] = plain
        list_domains_cmd(None, ctx.obj)
    else:
        # Default: show containers
        from navig.commands.docker import docker_ps

        docker_ps(ctx.obj, all=all, filter=filter, format="table")


@server_app.command("show")
def server_show(
    ctx: typer.Context,
    container: str | None = typer.Option(None, "--container", "-c", help="Container to inspect"),
    stats: bool = typer.Option(False, "--stats", help="Show container stats"),
):
    """Show server details."""
    if container:
        if stats:
            from navig.commands.docker import docker_stats

            docker_stats(ctx.obj, container=container, no_stream=True)
        else:
            from navig.commands.docker import docker_inspect

            docker_inspect(container, ctx.obj, format=None)
    else:
        ch.error("Specify --container <name>")
        raise typer.Exit(2)


@server_app.command("test")
def server_test(
    ctx: typer.Context,
    filesystem: bool = typer.Option(False, "--filesystem", help="Check filesystem"),
):
    """Test server configuration."""
    if filesystem:
        from navig.commands.maintenance import check_filesystem

        check_filesystem(ctx.obj)
    else:
        from navig.commands.webserver import test_config

        test_config(ctx.obj)


@server_app.command("run")
def server_run(
    ctx: typer.Context,
    container: str | None = typer.Option(None, "--container", "-c", help="Container name"),
    command: str | None = typer.Option(None, "--command", "--cmd", help="Command to execute"),
    enable: str | None = typer.Option(None, "--enable", help="Enable site/container"),
    disable: str | None = typer.Option(None, "--disable", help="Disable site/container"),
    restart: str | None = typer.Option(None, "--restart", help="Restart service/container"),
    stop: str | None = typer.Option(None, "--stop", help="Stop container"),
    start: str | None = typer.Option(None, "--start", help="Start container"),
    reload: bool = typer.Option(False, "--reload", help="Reload web server"),
    update_packages: bool = typer.Option(False, "--update-packages", help="Update system packages"),
    clean_packages: bool = typer.Option(False, "--clean-packages", help="Clean package cache"),
    cleanup_temp: bool = typer.Option(False, "--cleanup-temp", help="Clean temp files"),
    maintenance: bool = typer.Option(False, "--maintenance", help="Full maintenance"),
):
    """Run server operations."""
    if container and command:
        from navig.commands.docker import docker_exec

        docker_exec(container, command, ctx.obj, interactive=False, user=None, workdir=None)
    elif enable:
        from navig.commands.webserver import enable_site

        ctx.obj["site_name"] = enable
        enable_site(ctx.obj)
    elif disable:
        from navig.commands.webserver import disable_site

        ctx.obj["site_name"] = disable
        disable_site(ctx.obj)
    elif restart:
        from navig.commands.docker import docker_restart

        docker_restart(restart, ctx.obj, timeout=_DOCKER_OP_TIMEOUT)
    elif stop:
        from navig.commands.docker import docker_stop

        docker_stop(stop, ctx.obj, timeout=_DOCKER_OP_TIMEOUT)
    elif start:
        from navig.commands.docker import docker_start

        docker_start(start, ctx.obj)
    elif reload:
        from navig.commands.webserver import reload_server

        reload_server(ctx.obj)
    elif update_packages:
        from navig.commands.maintenance import update_packages

        update_packages(ctx.obj)
    elif clean_packages:
        from navig.commands.maintenance import clean_packages

        clean_packages(ctx.obj)
    elif cleanup_temp:
        from navig.commands.maintenance import cleanup_temp

        cleanup_temp(ctx.obj)
    elif maintenance:
        from navig.commands.maintenance import system_maintenance

        system_maintenance(ctx.obj)
    else:
        ch.error("Specify an action (--restart, --enable, --disable, etc.)")
        raise typer.Exit(2)


# ============================================================================
# TASK/WORKFLOW (Canonical 'task' group - alias for workflow)
# ============================================================================
