"""
Host Management Commands

NAVIG tracks every asset. Every host. Every operation.
"""

import os
import platform
import shlex
import sys
from pathlib import Path
from typing import Any

import typer

from navig import console_helper as ch
from navig.cli import show_subcommand_help
from navig.config import get_config_manager
from navig.registry.meta import command_meta

# Lazy import for ServerDiscovery - only loaded when discovery operations are needed
_server_discovery = None


def _get_server_discovery():
    """Lazy import ServerDiscovery to avoid loading paramiko on startup."""
    global _server_discovery
    if _server_discovery is None:
        from navig.discovery import ServerDiscovery

        _server_discovery = ServerDiscovery
    return _server_discovery


config_manager = get_config_manager()


def _is_ppk_format(key_path: str) -> bool:
    """
    Check if an SSH key file is in PuTTY PPK format.

    PPK files start with "PuTTY-User-Key-File" header.
    OpenSSH keys start with "-----BEGIN" or are binary.

    Args:
        key_path: Path to the SSH key file

    Returns:
        True if the file is in PPK format, False otherwise
    """
    try:
        expanded_path = Path(key_path).expanduser()
        if not expanded_path.exists():
            return False

        with open(expanded_path, encoding="utf-8", errors="ignore") as f:
            first_line = f.readline().strip()
            return first_line.startswith("PuTTY-User-Key-File")
    except Exception:
        return False


def _validate_ssh_key(key_path: str) -> tuple[bool, str]:
    """
    Validate an SSH key file and return (valid, message).

    Checks:
    1. File exists
    2. Not in PPK format (needs conversion)
    3. Basic OpenSSH format validation

    Returns:
        Tuple of (is_valid, error_or_info_message)
    """
    expanded_path = Path(key_path).expanduser()

    # Check if file exists
    if not expanded_path.exists():
        return False, f"SSH key file not found: {key_path}"

    # Check for PPK format
    if _is_ppk_format(key_path):
        ppk_msg = (
            f"SSH key '{key_path}' is in PuTTY PPK format.\n"
            f"OpenSSH requires a different format.\n\n"
            f"To convert your key:\n"
            f"  Option 1: Use PuTTYgen GUI:\n"
            f"    1. Open PuTTYgen\n"
            f"    2. Load your .ppk file\n"
            f"    3. Conversions → Export OpenSSH key\n"
            f"    4. Save as: {key_path}_openssh\n\n"
            f"  Option 2: Use command line (if puttygen is installed):\n"
            f'    puttygen "{key_path}" -O private-openssh -o "{key_path}_openssh"\n\n'
            f"Then use the converted key path."
        )
        return False, ppk_msg

    # Check for OpenSSH format (starts with -----BEGIN)
    try:
        with open(expanded_path, encoding="utf-8", errors="ignore") as f:
            content = f.read(100)
            if "-----BEGIN" in content:
                return True, "Valid OpenSSH key format"
            # Could be a binary key or other format - let SSH handle it
            return True, "Key file found (format will be validated by SSH)"
    except Exception as e:
        return False, f"Could not read key file: {e}"


@command_meta(
    summary="List all configured hosts",
    status="stable",
    since="2.4.18",
    tags=["infra", "ssh", "hosts"],
    examples=["navig host list", "navig host list --json"],
)
def list_hosts(options: dict[str, Any]):
    """List all configured hosts."""
    hosts = config_manager.list_hosts()

    if not hosts:
        from navig.cli.recovery import empty_list_recovery
        empty_list_recovery("host", "host add")
        return

    # Fast path for plain/raw output — just names, no config loading needed
    if options.get("raw") or options.get("plain"):
        for host in hosts:
            ch.raw_print(host)
        return

    active_host = config_manager.get_active_host()
    default_host = config_manager.global_config.get("default_host")
    show_all = options.get("all", False)
    output_format = options.get("format", "table")

    # Collect host data
    host_data = []
    for host in hosts:
        try:
            config = config_manager.load_host_config(host)
            apps = config_manager.list_apps(host)

            status_icons = []
            if host == active_host:
                status_icons.append("✓ Active")
            if host == default_host:
                status_icons.append("★ Default")

            host_info = {
                "name": host,
                "host": config.get("host", "N/A"),
                "user": config.get("user", "N/A"),
                "port": config.get("port", 22),
                "apps_count": len(apps),
                "status": " | ".join(status_icons) if status_icons else "",
                "is_active": host == active_host,
                "is_default": host == default_host,
            }

            if show_all:
                host_info["apps"] = apps
                host_info["ssh_key"] = config.get("ssh_key", "N/A")
                if "metadata" in config:
                    host_info["os"] = config["metadata"].get("os", "N/A")

            host_data.append(host_info)
        except Exception as e:
            host_data.append(
                {
                    "name": host,
                    "host": "ERROR",
                    "user": "",
                    "port": 0,
                    "apps_count": 0,
                    "status": str(e),
                    "is_active": False,
                    "is_default": False,
                }
            )

    # Output based on format
    if options.get("json"):
        import json

        ch.raw_print(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "command": "host.list",
                    "success": True,
                    "hosts": host_data,
                    "count": len(host_data),
                    "active_host": active_host,
                    "default_host": default_host,
                },
                indent=2,
                sort_keys=True,
            )
        )
    elif output_format == "json":
        import json

        print(json.dumps(host_data, indent=2))
    elif output_format == "yaml":
        import yaml

        print(yaml.dump(host_data, default_flow_style=False, sort_keys=False))
    else:  # table format
        # Create rich table with color-coded status
        if show_all:
            table = ch.create_table(
                title="Configured Hosts (Detailed)",
                columns=[
                    {"name": "Name", "style": "cyan"},
                    {"name": "Host", "style": "green"},
                    {"name": "User", "style": "blue"},
                    {"name": "Port", "style": "magenta"},
                    {"name": "Apps", "style": "yellow"},
                    {"name": "Status", "style": "yellow"},
                ],
            )

            for host_info in host_data:
                # Color-code active/default hosts
                name_style = (
                    "bold green"
                    if host_info["is_active"]
                    else ("bold yellow" if host_info["is_default"] else "cyan")
                )

                table.add_row(
                    f"[{name_style}]{host_info['name']}[/{name_style}]",
                    host_info["host"],
                    host_info["user"],
                    str(host_info["port"]),
                    str(host_info["apps_count"]),
                    host_info["status"],
                )
        else:
            table = ch.create_table(
                title="Configured Hosts",
                columns=[
                    {"name": "Name", "style": "cyan"},
                    {"name": "Host", "style": "green"},
                    {"name": "User", "style": "blue"},
                    {"name": "Status", "style": "yellow"},
                ],
            )

            for host_info in host_data:
                # Color-code active/default hosts
                name_style = (
                    "bold green"
                    if host_info["is_active"]
                    else ("bold yellow" if host_info["is_default"] else "cyan")
                )

                table.add_row(
                    f"[{name_style}]{host_info['name']}[/{name_style}]",
                    host_info["host"],
                    host_info["user"],
                    host_info["status"],
                )

        ch.print_table(table)


def use_host(name: str, options: dict[str, Any]):
    """Switch active host context (global).

    Sets the global active host in ~/.navig/cache/active_host.txt.
    This affects all terminals that don't have a project-local config.

    Note: Project-local .navig/config.yaml takes precedence over this global setting.
    """
    if not config_manager.host_exists(name):
        ch.error(f"Host '{name}' not found", "Use 'navig host list' to see available hosts.")
        raise typer.Exit(2)

    config_manager.set_active_host(name)

    if not options.get("quiet"):
        ch.success(f"Switched to host: {name}")

        # Check if there's a local override that would take precedence
        local_navig_dir = Path.cwd() / ".navig"
        if local_navig_dir.exists() and local_navig_dir.is_dir():
            local_config = config_manager.get_local_config()
            local_host = local_config.get("active_host")
            if local_host and local_host != name:
                ch.dim("💡 Note: This directory has a local override (.navig/config.yaml)")
                ch.dim(f"   Local active_host: {local_host} (takes precedence here)")


def show_current_host(options: dict[str, Any]):
    """Show currently active host with source information."""
    active, source = config_manager.get_active_host(return_source=True)

    if options.get("raw"):
        ch.raw_print(active if active else "")
        return

    if not active:
        ch.warning("No active host", "Use 'navig host use <name>' to activate one.")
        return

    # Map source to display format
    source_display = {
        "env": "🔧 env (NAVIG_ACTIVE_HOST)",
        "local": "📍 local (.navig/config.yaml)",
        "legacy": "📄 legacy (.navig file)",
        "global": "🌐 global (~/.navig/cache/)",
        "default": "⚙️  default (from config)",
        "none": "none",
    }

    try:
        config = config_manager.load_host_config(active)
        ch.info(f"Source: {source_display.get(source, source)}")
        ch.print_server_info(active, config)
    except Exception as e:
        ch.error("Error loading host config", str(e))
        raise typer.Exit(1) from e


def set_default_host(name: str, options: dict[str, Any]):
    """Set default host."""
    if not config_manager.host_exists(name):
        ch.error(f"Host '{name}' not found")
        raise typer.Exit(2)

    config_manager.update_global_config({"default_host": name})

    if not options.get("quiet"):
        ch.success(f"Default host set to: {name}")


def add_host(name: str, options: dict[str, Any]):
    """Add new host configuration (interactive wizard with auto-discovery)."""
    if config_manager.host_exists(name):
        ch.error(f"Host '{name}' already exists.")
        raise typer.Exit(1)

    ch.info(f"Adding new host: {name}")
    ch.dim("Press Ctrl+C to cancel at any time.\n")

    # Step 1: SSH Authentication
    ch.header("SSH Authentication")
    host = ch.prompt_input("SSH Host")
    port = int(ch.prompt_input("SSH Port", default="22"))
    user = ch.prompt_input("SSH User", default="root")

    auth_method = ch.prompt_choice("Authentication method", ["key", "password"], default="key")

    ssh_key = None
    ssh_password = None

    if auth_method == "key":
        while True:
            ssh_key = ch.prompt_input("SSH Key Path", default="~/.ssh/id_rsa")

            # Validate the SSH key
            is_valid, message = _validate_ssh_key(ssh_key)
            if is_valid:
                break
            else:
                ch.error("Invalid SSH key:")
                # Print multi-line message properly
                for line in message.split("\n"):
                    ch.info(f"  {line}")
                ch.newline()
                if not ch.confirm_action("Try a different key path?", default=True):
                    ch.warning("Host setup cancelled.")
                    return
    else:
        ssh_password = ch.prompt_input("SSH Password", password=True)

    # Step 2: Test connection and run auto-discovery
    ch.header("Host Auto-Discovery")

    ssh_config = {
        "host": host,
        "port": port,
        "user": user,
        "ssh_key": ssh_key,
        "ssh_password": ssh_password,
    }

    # Get debug logger from options if available
    debug_logger = options.get("debug_logger") if options else None
    ServerDiscovery = _get_server_discovery()
    discovery = ServerDiscovery(ssh_config, debug_logger=debug_logger)

    # Test connection
    ch.step("Testing SSH connection...")
    if not discovery.test_connection():
        ch.error("✗ Connection failed")
        ch.error("Could not connect to host. Please check your credentials.")
        ch.info("")
        ch.info("Troubleshooting steps:")
        ch.info("  1. Verify SSH key permissions: chmod 600 ~/.ssh/id_rsa")
        ch.info("  2. Test manual connection: ssh user@host")
        ch.info("  3. Check firewall allows port 22 (or custom SSH port)")
        ch.info("  4. Verify host key in ~/.ssh/known_hosts")
        ch.info("  5. Check host SSH logs: tail -f /var/log/auth.log")

        if not ch.confirm_action("Continue without auto-discovery?", default=False):
            ch.warning("Host setup cancelled.")
            return
        discovered = {}
    else:
        ch.success("✓ Connection successful\n")

        # Run auto-discovery (skip web root - that's app-specific)
        if ch.confirm_action("Run auto-discovery to detect host configuration?", default=True):
            discovered = discovery.discover_all(progress=True, skip_web_root=True)
        else:
            discovered = {}

    # Step 3: Database configuration (with auto-detected root credentials)
    ch.header("Database Configuration")

    # Get discovered database info
    discovered_dbs = discovered.get("databases", [])
    if discovered_dbs:
        db_default = discovered_dbs[0]
        db_type = db_default["type"]
        db_port = db_default["port"]
        db_version = db_default.get("version", "Unknown")

        ch.success(f"Detected {db_type.upper()} {db_version} on port {db_port}")

        # Check if root credentials were auto-detected
        root_user = db_default.get("root_user", "root")
        root_password = db_default.get("root_password")

        if root_password and root_password != "<encrypted>":
            ch.success(f"Auto-detected root credentials for user '{root_user}'")
            ch.dim("Root credentials will be stored for server management tasks.")

            # Ask if user wants to use auto-detected credentials
            use_auto_creds = ch.confirm_action("Use auto-detected root credentials?", default=True)
            if not use_auto_creds:
                root_user = ch.prompt_input("Database Root User", default=root_user)
                root_password = ch.prompt_input("Database Root Password", password=True)
        elif root_password == "<encrypted>":
            ch.warning("Root credentials are encrypted in mysql_config_editor")
            ch.dim("You can use mysql commands without password on the server.")
            root_user = db_default.get("root_user", "root")
            root_password = None  # Will use mysql_config_editor
        else:
            ch.warning("Could not auto-detect root credentials")
            if ch.confirm_action("Enter root credentials now?", default=True):
                root_user = ch.prompt_input("Database Root User", default="root")
                root_password = ch.prompt_input("Database Root Password", password=True)
            else:
                root_user = "root"
                root_password = None
                ch.warning("Root credentials can be added later by editing the config.")
    else:
        ch.dim("No database detected. Manual configuration required.")
        if ch.confirm_action("Configure database now?", default=True):
            db_type = ch.prompt_input("Database Type", default="mysql")
            db_port = int(ch.prompt_input("Remote Database Port", default="3306"))
            root_user = ch.prompt_input("Database Root User", default="root")
            root_password = ch.prompt_input("Database Root Password", password=True)
        else:
            db_type = "mysql"
            db_port = 3306
            root_user = "root"
            root_password = None
            ch.warning("Skipping database configuration. You can configure it later.")

    # Store root credentials at host level (for server management)
    database = {
        "type": db_type,
        "remote_port": db_port,
        "local_tunnel_port": 3307,
        "root_user": root_user,
        "root_password": root_password,
    }

    # Step 4: Server Paths (host-level only, no web root)
    ch.header("Server Paths")
    ch.dim("Note: Web root is app-specific and will be configured when adding apps.\n")

    paths = {
        "logs": "",
        "php_config": "",
        "nginx_config": "",
    }

    # Get log paths from discovery
    log_paths = discovered.get("log_paths", [])
    if log_paths:
        paths["logs"] = log_paths[0]  # Use first detected log path
        ch.success(f"Detected log directory: {paths['logs']}")

    # Get PHP config path from discovery
    php_info = discovered.get("php_info", {})
    if php_info.get("config_path"):
        paths["php_config"] = php_info["config_path"]
        ch.success(f"Detected PHP config: {paths['php_config']}")

    # Get Nginx config from discovery
    web_servers = discovered.get("web_servers", [])
    for ws in web_servers:
        if ws["type"] == "nginx" and "sites_path" in ws:
            paths["nginx_config"] = ws["sites_path"]
            ch.success(f"Detected Nginx config: {paths['nginx_config']}")

    # Step 5: Services (with smart defaults from discovery)
    services = {
        "web": "nginx",
        "php": "php-fpm",
        "database": "mysql",
        "cache": "redis-server",
    }

    # Update services from discovery
    if web_servers:
        services["web"] = web_servers[0]["type"]

    if discovered_dbs:
        services["database"] = discovered_dbs[0].get("service_name", "mysql")

    if php_info.get("fpm_service"):
        services["php"] = php_info["fpm_service"]

    # Step 6: Metadata
    metadata = {
        "os": discovered.get("os", ""),
        "php_version": php_info.get("version", "") if php_info else "",
        "mysql_version": discovered_dbs[0].get("version", "") if discovered_dbs else "",
        "last_inspected": None,
    }

    # Create host config
    config = config_manager.create_server_config(
        name=name,
        host=host,
        port=port,
        user=user,
        ssh_key=ssh_key,
        ssh_password=ssh_password,
        database=database,
        paths=paths,
        services=services,
    )

    # Update metadata
    config["metadata"].update(metadata)

    # Save host configuration using the correct method (saves to hosts/ directory)
    try:
        config_manager.save_host_config(name, config)
    except Exception as e:
        ch.error("Failed to save host configuration", str(e))
        raise typer.Exit(1) from e

    ch.success(f"✓ Host '{name}' configured successfully!\n")

    # Show summary
    ch.header("Configuration Summary")
    ch.console.print(f"[green]Host: {host}:{port}[/green]")
    ch.console.print(f"[green]User: {user}[/green]")
    ch.console.print(f"[green]OS: {metadata['os']}[/green]")
    if metadata["php_version"]:
        ch.console.print(f"[green]PHP: {metadata['php_version']}[/green]")
    if metadata["mysql_version"]:
        ch.console.print(f"[green]Database: {db_type} {metadata['mysql_version']}[/green]")
    if paths.get("web_root"):
        ch.console.print(f"[green]Web Root: {paths['web_root']}[/green]")

    # Ask if they want to make it active
    ch.newline()
    if ch.confirm_action("Make this the active host?", default=True):
        config_manager.set_active_host(name)
        ch.success(f"✓ Active host set to: {name}")


def remove_host(name: str, options: dict[str, Any]):
    """Remove host configuration."""
    quiet = options.get("quiet", False)

    if not config_manager.host_exists(name):
        if not quiet:
            ch.error(f"Host '{name}' not found.")
        raise typer.Exit(2)

    if options.get("dry_run"):
        if not quiet:
            ch.info(f"DRY RUN: would remove host '{name}' and clear any selector naming it.")
        return

    if not options.get("yes"):
        if not ch.confirm_action(f"Are you sure you want to remove host '{name}'?"):
            ch.warning("Cancelled.")
            return

    config_manager.delete_host_config(name)
    _clear_host_selectors(name)

    if not quiet:
        ch.success(f"Host '{name}' removed.")


def _clear_host_selectors(name: str) -> list[str]:
    """Clear every persisted selector that names ``name`` (the sources
    ``get_active_host`` resolves): project ``.navig/config.yaml``, the legacy
    ``.navig`` file, the ``navig host use`` cache, global ``active_host`` and
    ``default_host``. Each is read raw — ``get_active_host()`` filters deleted
    hosts — and any left in place would silently re-activate a re-added host
    of the same name, or let a project-local removal fall through to another."""
    cleared: list[str] = []
    local_navig = Path.cwd() / ".navig"  # the same root ContextManager resolves
    if local_navig.is_dir():
        local = config_manager.get_local_config(local_navig.parent)
        if str(local.get("active_host") or "").strip() == name:
            local.pop("active_host", None)
            config_manager.set_local_config(local, local_navig.parent)
            cleared.append("project")
    elif local_navig.is_file():
        try:
            content = local_navig.read_text(encoding="utf-8").strip()
        except OSError:
            content = ""
        if content.split(":", 1)[0].strip() == name:
            local_navig.unlink(missing_ok=True)
            cleared.append("legacy")
    cache = config_manager.active_host_file
    try:
        cached = cache.read_text(encoding="utf-8").strip() if cache.exists() else ""
    except OSError:
        cached = ""
    if cached == name:
        cache.unlink(missing_ok=True)
        cleared.append("user")
    for key in ("active_host", "default_host"):
        if str(config_manager.global_config.get(key) or "").strip() == name:
            config_manager.set_global(key, None)
            cleared.append(key)
    return cleared


def inspect_host(options: dict[str, Any]) -> dict[str, Any] | None:
    """
    Auto-discover host details and update configuration.

    Returns:
        Dict with discovery results if successful, None if failed:
        {
            'discovered': {...},  # Raw discovery data
            'detected_templates': {...},  # Detected templates
            'updates': {...}  # Metadata updates
        }
    """
    from navig.server_template_manager import ServerTemplateManager

    silent = options.get("silent", False)  # Don't print output if True

    active = config_manager.get_active_host()
    if not active:
        if not silent:
            ch.error("No active host. Use 'navig host use <name>' first.")
        return None

    if not silent:
        ch.info(f"Inspecting host: {active}\n")

    # Load existing config
    try:
        host_config = config_manager.load_host_config(active)
    except Exception as e:
        if not silent:
            ch.error(f"Error loading host config: {e}")
        return None

    # Run discovery
    ssh_config = {
        "host": host_config["host"],
        "port": host_config.get("port", 22),
        "user": host_config["user"],
        "ssh_key": host_config.get("ssh_key"),
        "ssh_password": host_config.get("ssh_password"),
    }

    # Get debug logger from options if available
    debug_logger = options.get("debug_logger") if options else None
    ServerDiscovery = _get_server_discovery()
    discovery = ServerDiscovery(ssh_config, debug_logger=debug_logger)

    # Test connection
    if not discovery.test_connection():
        if not silent:
            ch.error("✗ Could not connect to host")
        return None

    # Run full discovery (suppress progress output if silent)
    discovered = discovery.discover_all(progress=not silent)

    # Discover templates (suppress progress output if silent)
    detected_templates = discovery.discover_templates(progress=not silent)

    if not discovered:
        if not silent:
            ch.warning("No new information discovered")
        return None

    # Update host configuration with discovered info
    updates = {
        "metadata": {
            "os": discovered.get("os", host_config.get("metadata", {}).get("os", "")),
            "kernel": discovered.get("kernel", ""),
            "php_version": discovered.get("version", ""),  # PHP version is flat key
            "mysql_version": "",
        }
    }

    # Update database info
    discovered_dbs = discovered.get("databases", [])
    if discovered_dbs:
        db = discovered_dbs[0]
        if "database" in host_config:
            host_config["database"]["type"] = db["type"]
            host_config["database"]["remote_port"] = db["port"]
        updates["metadata"]["mysql_version"] = db.get("version", "")

    # Update PHP services and paths
    if discovered.get("fpm_service"):
        if "services" not in host_config:
            host_config["services"] = {}
        host_config["services"]["php"] = discovered["fpm_service"]
    if discovered.get("config_path"):
        if "paths" not in host_config:
            host_config["paths"] = {}
        host_config["paths"]["php_config"] = discovered["config_path"]

    # Update web server info
    web_servers = discovered.get("web_servers", [])
    if web_servers:
        ws = web_servers[0]
        if "services" not in host_config:
            host_config["services"] = {}
        host_config["services"]["web"] = ws["type"]

        if ws["type"] == "nginx" and "sites_path" in ws:
            if "paths" not in host_config:
                host_config["paths"] = {}
            host_config["paths"]["nginx_config"] = ws["sites_path"]

    # Update paths
    if discovered.get("web_root"):
        if "paths" not in host_config:
            host_config["paths"] = {}
        if not host_config["paths"].get("web_root"):
            host_config["paths"]["web_root"] = discovered["web_root"]

    log_paths = discovered.get("log_paths", [])
    if log_paths:
        if "paths" not in host_config:
            host_config["paths"] = {}
        if not host_config["paths"].get("logs"):
            host_config["paths"]["logs"] = log_paths[0]

    # Save updated configuration
    config_manager.update_host_metadata(active, updates["metadata"])

    # Initialize detected templates
    if detected_templates and not silent:
        ch.dim("")  # Spacing
        template_manager = ServerTemplateManager(config_manager)
        template_manager.initialize_templates_from_detection(active, detected_templates)

    if not silent:
        ch.success(f"✓ Host '{active}' configuration updated\n")
        ch.header("Updated Information")
        ch.console.print(f"[green]OS: {updates['metadata']['os']}[/green]")
        if updates["metadata"]["php_version"]:
            ch.console.print(f"[green]PHP: {updates['metadata']['php_version']}[/green]")
        if updates["metadata"]["mysql_version"]:
            ch.console.print(f"[green]Database: {updates['metadata']['mysql_version']}[/green]")
        if detected_templates:
            ch.console.print(f"[cyan]Templates: {', '.join(detected_templates.keys())}[/cyan]")

    # Return discovery results for silent mode (used by interactive menu)
    return {
        "discovered": discovered,
        "detected_templates": detected_templates,
        "updates": updates,
    }


def edit_host(options: dict[str, Any]) -> None:
    """Open host configuration in default editor (YAML file)."""
    import os
    import subprocess

    host_name = options.get("host_name")

    if not host_name:
        ch.error("Host name is required")
        raise typer.Exit(1)

    # Verify host exists
    if not config_manager.host_exists(host_name):
        ch.error(
            f"Host '{host_name}' not found",
            "Use 'navig host list' to see available hosts.",
        )
        raise typer.Exit(2)

    # Get host config file path
    host_file = config_manager.hosts_dir / f"{host_name}.yaml"

    if not host_file.exists():
        # Try legacy format
        host_file = config_manager.apps_dir / f"{host_name}.yaml"

        if not host_file.exists():
            ch.error(f"Configuration file not found for host '{host_name}'")
            raise typer.Exit(2)

    # Determine editor
    editor = os.environ.get("EDITOR") or os.environ.get("VISUAL")

    if not editor:
        # Use platform-specific defaults
        system = platform.system()
        if system == "Windows":
            editor = "notepad"
        elif system == "Darwin":  # macOS
            editor = "open -e"
        else:  # Linux
            editor = "nano"

    ch.info(f"Opening {host_file} in {editor}...")

    try:
        # Open editor - use shlex.split for safe argument parsing
        if platform.system() == "Windows" and editor == "notepad":
            subprocess.run([editor, str(host_file)], check=True)
        else:
            # Safely split editor command and add file path
            editor_cmd = shlex.split(editor)
            editor_cmd.append(str(host_file))
            subprocess.run(editor_cmd, check=True)

        ch.success("✓ Configuration file closed")
        ch.dim("Changes will take effect immediately.")
    except subprocess.CalledProcessError as e:
        ch.error("Error opening editor", str(e))
        raise typer.Exit(1) from e
    except Exception as e:
        ch.error("Unexpected error", str(e))
        raise typer.Exit(1) from e


def clone_host(options: dict[str, Any]) -> None:
    """Clone an existing host configuration."""
    source_name = options.get("source_name")
    new_name = options.get("new_name")

    if not source_name or not new_name:
        ch.error("Both source and new host names are required")
        raise typer.Exit(1)

    # Verify source exists
    if not config_manager.host_exists(source_name):
        ch.error(
            f"Source host '{source_name}' not found",
            "Use 'navig host list' to see available hosts.",
        )
        raise typer.Exit(2)

    # Verify new name doesn't exist
    if config_manager.host_exists(new_name):
        ch.error(f"Host '{new_name}' already exists")
        raise typer.Exit(1)

    # Load source configuration
    try:
        source_config = config_manager.load_host_config(source_name)
    except Exception as e:
        ch.error("Error loading source host configuration", str(e))
        raise typer.Exit(1) from e

    # Update name in cloned config
    source_config["name"] = new_name

    # Prompt for new host details
    ch.info(f"Cloning host '{source_name}' to '{new_name}'")
    ch.dim("Update the following fields (press Enter to keep current value):\n")

    # Prompt for host
    current_host = source_config.get("host", "")
    new_host = ch.prompt_input(f"Host [{current_host}]")
    if new_host:
        source_config["host"] = new_host

    # Prompt for user
    current_user = source_config.get("user", "")
    new_user = ch.prompt_input(f"User [{current_user}]")
    if new_user:
        source_config["user"] = new_user

    # Prompt for port
    current_port = source_config.get("port", 22)
    new_port_str = ch.prompt_input(f"Port [{current_port}]")
    if new_port_str:
        try:
            source_config["port"] = int(new_port_str)
        except ValueError:
            ch.warning(f"Invalid port number, keeping {current_port}")

    # Save cloned configuration
    try:
        config_manager.save_host_config(new_name, source_config)
        ch.success(f"✓ Host '{new_name}' created as clone of '{source_name}'\n")

        # Show next steps
        ch.header("Next Steps")
        ch.info(f"1. Edit configuration: navig host edit {new_name}")
        ch.info(f"2. Test connection: navig host test {new_name}")
        ch.info(f"3. Set as active: navig host use {new_name}")
    except Exception as e:
        ch.error("Error saving cloned host configuration", str(e))
        raise typer.Exit(1) from e


def _test_with_stored_password(host_name: str, host_config: dict, *, silent: bool) -> None:
    """`host test` for a password host: the same paramiko path real commands take.

    Raises RuntimeError on failure; the password itself is never printed.
    """
    from navig.discovery import ServerDiscovery

    if not silent:
        ch.dim("Auth: stored password (resolved from the vault when it is a ref)")
    ok, out, err = ServerDiscovery(host_config)._execute_ssh('echo "Connection successful"')
    if ok and "Connection successful" in out:
        if not silent:
            ch.success(f"SSH connection to '{host_name}' successful (password auth)!")
        return
    error_msg = (err or "no response").strip()
    if not silent:
        ch.error("SSH connection failed (password auth)", error_msg)
        if "Authentication failed" in error_msg or "Permission denied" in error_msg:
            ch.dim("\n💡 The stored password was rejected — update it:")
            ch.dim(f"  navig vault set vault://hosts/{host_name}/ssh")
    raise RuntimeError(f"SSH connection failed: {error_msg}")


def test_host(options: dict[str, Any]) -> None:
    """Test host connectivity.

    Uses SSH for remote hosts and a local shell probe for local hosts.

    Raises:
        RuntimeError: If connectivity check fails
    """
    import subprocess

    host_name = options.get("host_name")
    verbose = options.get("verbose", False)
    silent = options.get("silent", False)  # Don't print output if True

    if not host_name:
        # Use active host if not specified
        host_name = config_manager.get_active_host()

    if not host_name:
        ch.error("No host specified and no active host configured")
        raise RuntimeError("No host specified")

    # Verify host exists
    if not config_manager.host_exists(host_name):
        ch.error(
            f"Host '{host_name}' not found",
            "Use 'navig host list' to see available hosts.",
        )
        raise RuntimeError(f"Host '{host_name}' not found")

    # Load host configuration
    try:
        host_config = config_manager.load_host_config(host_name)
    except Exception as e:
        ch.error("Error loading host configuration", str(e))
        raise

    # Show connection details (unless silent mode)
    if not silent:
        ch.info(f"Testing host connectivity for '{host_name}'...")
        ch.dim(f"Host: {host_config.get('host')}")
        ch.dim(f"User: {host_config.get('user')}")
        ch.dim(f"Port: {host_config.get('port', 22)}")

    # Local host path: avoid SSH and run a direct local probe
    if config_manager.is_local_host(host_name):
        probe_cmd = [sys.executable, "-c", "print('LOCAL_OK')"]
        if verbose and not silent:
            ch.dim(f"Local probe command: {' '.join(probe_cmd)}")
        try:
            result = subprocess.run(probe_cmd, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                if not silent:
                    ch.success(f"Local host '{host_name}' is ready (SSH skipped).")
                return
            error_msg = result.stderr.strip() or result.stdout.strip() or "Unknown local error"
            if not silent:
                ch.error("Local host test failed", error_msg)
            raise RuntimeError(f"Local host test failed: {error_msg}")
        except subprocess.TimeoutExpired as _exc:
            if not silent:
                ch.error("Local host test timed out", "Local shell probe exceeded timeout.")
            raise RuntimeError("Local host test timed out") from _exc
        except RuntimeError:
            raise
        except Exception as e:
            if not silent:
                ch.error("Local host test failed", str(e))
            raise RuntimeError(f"Local host test failed: {e}") from e

    # A host with a stored password (plaintext or a vault ref, resolved above) is reached
    # by every real command through paramiko WITH that password (discovery._execute_ssh).
    # The OpenSSH probe below runs BatchMode=yes with keys only, so for such a host it
    # tested a path nothing uses and reported a working host as broken.
    if host_config.get("ssh_password"):
        _test_with_stored_password(host_name, host_config, silent=silent)
        return

    # Build SSH command — resolve full path on Windows to avoid FileNotFoundError
    # Note: 32-bit Python on 64-bit Windows has System32→SysWOW64 redirection,
    # so ssh.exe (64-bit) must be found via SysNative alias.
    import pathlib
    import shutil

    ssh_binary = shutil.which("ssh") or shutil.which("ssh.exe")
    if ssh_binary is None:
        _sysroot = os.environ.get("SystemRoot", "C:/Windows")
        for _candidate in [
            pathlib.Path(_sysroot)
            / "SysNative"
            / "OpenSSH"
            / "ssh.exe",  # 32-bit process on 64-bit OS
            pathlib.Path(_sysroot) / "System32" / "OpenSSH" / "ssh.exe",  # native path
            pathlib.Path(os.environ.get("ProgramFiles", "C:/Program Files"))
            / "OpenSSH"
            / "ssh.exe",
            pathlib.Path(os.environ.get("ProgramFiles(x86)", "")) / "OpenSSH" / "ssh.exe",
        ]:
            if _candidate.exists():
                ssh_binary = str(_candidate)
                break
    if ssh_binary is None:
        ch.error("SSH client not found", "Please install OpenSSH client.")
        raise RuntimeError("SSH client not found")
    ssh_cmd = [
        ssh_binary,
        "-o",
        "ConnectTimeout=10",
        "-o",
        "BatchMode=yes",
        "-p",
        str(host_config.get("port", 22)),
    ]

    # Add verbose flag if requested
    if verbose:
        ssh_cmd.append("-v")

    # Add SSH key if specified
    ssh_key = host_config.get("ssh_key")
    if ssh_key:
        ssh_key_path = os.path.expanduser(ssh_key)
        if verbose and not silent:
            ch.dim(f"SSH Key: {ssh_key_path}")

        # Check if key file exists
        if not os.path.exists(ssh_key_path):
            ch.error("SSH key file not found", ssh_key_path)
            raise RuntimeError(f"SSH key file not found: {ssh_key_path}")

        ssh_cmd.extend(["-i", ssh_key_path])
    else:
        if verbose:
            ch.dim("No SSH key configured (will use default keys)")

    # Add user@host
    ssh_cmd.append(f"{host_config.get('user')}@{host_config.get('host')}")

    # Add test command
    ssh_cmd.append('echo "Connection successful"')

    if verbose:
        ch.dim(f"\nSSH Command: {' '.join(ssh_cmd)}\n")

    try:
        # UTF-8: remote output over SSH, not local console output.
        result = subprocess.run(
            ssh_cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=15
        )

        if result.returncode == 0:
            if not silent:
                ch.success(f"SSH connection to '{host_name}' successful!")
                if result.stdout.strip():
                    ch.dim(f"Response: {result.stdout.strip()}")
        else:
            error_msg = result.stderr.strip() or "Unknown error"
            if not silent:
                ch.error("SSH connection failed", error_msg)

                # Provide helpful hints based on error message
                if "Permission denied" in error_msg:
                    ch.dim("\n💡 Troubleshooting tips:")
                    if ssh_key:
                        ch.dim("  • Verify the SSH key is authorized on the server")
                        ch.dim("  • Check ~/.ssh/authorized_keys on the server")
                        ch.dim(f"  • Ensure key file has correct permissions: {ssh_key_path}")
                    else:
                        ch.dim("  • No SSH key configured - add one with 'navig host edit'")
                        ch.dim("  • Or ensure password authentication is enabled on server")
                elif "Connection refused" in error_msg:
                    ch.dim("\n💡 SSH service may not be running on the server")
                elif "No route to host" in error_msg:
                    ch.dim("\n💡 Check if the host IP address is correct")

            raise RuntimeError(f"SSH connection failed: {error_msg}")

    except subprocess.TimeoutExpired as _exc:
        ch.error("Connection timeout", "Host may be unreachable or SSH service not running.")
        raise RuntimeError("Connection timeout") from _exc
    except FileNotFoundError as _exc:
        ch.error("SSH client not found", "Please install OpenSSH client.")
        raise RuntimeError("SSH client not found") from _exc
    except TypeError as e:
        ch.error("Configuration error", f"Invalid SSH configuration: {str(e)}")
        raise
    except RuntimeError:
        # Re-raise RuntimeError (already handled above)
        raise
    except Exception as e:
        ch.error("Connection test failed", str(e))
        raise RuntimeError(f"Connection test failed: {str(e)}") from e


def info_host(options: dict[str, Any]) -> None:
    """Show detailed host information (IP, port, user, apps count, etc.)."""
    host_name = options.get("host_name")
    json_output = options.get("json", False)

    if not host_name:
        # Use active host if not specified
        host_name = config_manager.get_active_host()

    if not host_name:
        ch.error("No host specified and no active host configured")
        raise typer.Exit(1)

    # Verify host exists
    if not config_manager.host_exists(host_name):
        ch.error(
            f"Host '{host_name}' not found",
            "Use 'navig host list' to see available hosts.",
        )
        raise typer.Exit(2)

    # Load host configuration
    try:
        host_config = config_manager.load_host_config(host_name)
    except Exception as e:
        ch.error("Error loading host configuration", str(e))
        raise typer.Exit(1) from e

    # Get additional info
    active_host = config_manager.get_active_host()
    default_host = config_manager.global_config.get("default_host")
    apps = config_manager.list_apps(host_name)

    # Build info dictionary
    info = {
        "name": host_name,
        "host": host_config.get("host"),
        "port": host_config.get("port", 22),
        "user": host_config.get("user"),
        "ssh_key": host_config.get("ssh_key"),
        "default_app": host_config.get("default_app"),
        "apps_count": len(apps),
        "apps": apps,
        "is_active": host_name == active_host,
        "is_default": host_name == default_host,
    }

    # Add metadata if available
    if "metadata" in host_config:
        info["metadata"] = host_config["metadata"]

    # Output format
    if json_output:
        import json

        ch.raw_print(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "command": "host.show",
                    "success": True,
                    "host": info,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        ch.header(f"Host Information: {host_name}")
        ch.newline()

        # Connection details
        ch.subheader("Connection Details")
        ch.info(f"  Host:     {info['host']}")
        ch.info(f"  Port:     {info['port']}")
        ch.info(f"  User:     {info['user']}")
        if info["ssh_key"]:
            ch.info(f"  SSH Key:  {info['ssh_key']}")
        ch.newline()

        # Status
        ch.subheader("Status")
        status_items = []
        if info["is_active"]:
            status_items.append("✓ Active")
        if info["is_default"]:
            status_items.append("★ Default")
        if status_items:
            ch.info(f"  {', '.join(status_items)}")
        else:
            ch.dim("  Not active or default")
        ch.newline()

        # Apps
        ch.subheader(f"Apps ({info['apps_count']})")
        if apps:
            for app in apps:
                is_default = app == info["default_app"]
                marker = "★ " if is_default else "  "
                ch.info(f"{marker}{app}")
        else:
            ch.dim("  No apps configured")
        ch.newline()

        # Metadata
        if "metadata" in info:
            ch.subheader("System Information")
            metadata = info["metadata"]
            if "os" in metadata:
                ch.info(f"  OS:       {metadata['os']}")
            if "php_version" in metadata:
                ch.info(f"  PHP:      {metadata['php_version']}")
            if "mysql_version" in metadata:
                ch.info(f"  Database: {metadata['mysql_version']}")
            ch.newline()

        # Configuration file location
        host_file = config_manager.hosts_dir / f"{host_name}.yaml"
        if not host_file.exists():
            host_file = config_manager.apps_dir / f"{host_name}.yaml"

        ch.dim(f"Configuration: {host_file}")


# ============================================================================
# HOST MANAGEMENT COMMANDS
# ============================================================================

host_app = typer.Typer(
    help="Manage remote hosts",
    invoke_without_command=True,
    no_args_is_help=False,
)


@host_app.callback()
def host_callback(ctx: typer.Context):
    """Host management - run without subcommand for help."""
    # Nine subcommands below write into ctx.obj (`ctx.obj["plain"] = plain`, …). Reached
    # any way other than through the root `navig` callback — a test, a direct sub-app
    # invocation — ctx.obj is None and that assignment dies with "'NoneType' object does
    # not support item assignment". This group callback runs before every subcommand, so
    # it is the one place that can guarantee the dict.
    ctx.ensure_object(dict)
    if ctx.invoked_subcommand is None:
        import os as _os  # noqa: PLC0415

        if _os.environ.get("NAVIG_LAUNCHER", "fuzzy") == "legacy":
            show_subcommand_help("host", ctx)
            raise typer.Exit()
        from navig.cli.launcher import smart_launch  # noqa: PLC0415

        smart_launch("host", host_app)


@host_app.command("list")
@command_meta(
    summary="List hosts from current workspace",
    status="stable",
    since="2.4.18",
    tags=["infra", "ssh", "hosts"],
    examples=["navig host list", "navig host list --all"],
)
def host_list(
    ctx: typer.Context,
    all: bool = typer.Option(False, "--all", "-a", help="Show detailed information"),
    format: str = typer.Option("table", "--format", "-f", help="Output format: table, json, yaml"),
    plain: bool = typer.Option(
        False, "--plain", help="Output plain text (one host per line) for scripting"
    ),
    json: bool = typer.Option(False, "--json", help="Output JSON"),
):
    """List all configured hosts."""
    from navig.commands.host import list_hosts

    ctx.obj["all"] = all
    ctx.obj["format"] = "json" if json else format
    ctx.obj["plain"] = plain
    if json:
        ctx.obj["json"] = True
    list_hosts(ctx.obj)


@host_app.command("use")
def host_use(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Host name to activate"),
    default: bool = typer.Option(False, "--default", "-d", help="Also set as default host"),
):
    """Switch active host context (global)."""
    from navig.commands.host import set_default_host, use_host

    if name is None:
        hosts = config_manager.list_hosts()
        if not hosts:
            ch.error(
                "No hosts configured. Run 'navig host add' or 'navig host discover-local' first."
            )
            raise typer.Exit(1)
        if len(hosts) == 1:
            name = hosts[0]
            ch.dim(f"Auto-selected: {name}")
        else:
            name = ch.prompt_choice("Select host to activate", choices=hosts)

    use_host(name, ctx.obj)
    if default:
        set_default_host(name, ctx.obj)


@host_app.command("deploy")
def host_deploy(
    name: str | None = typer.Argument(None, help="Host to install + start NAVIG on (omit to pick)."),
    public_url: str = typer.Option(
        "", "--public-url", help="If this host is a VPS with a public URL, also set `cloud direct` to it."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan; change nothing."),
    profile: str = typer.Option(
        "", "--profile", help="Installation profile for the host (cli, minimal, server, full); it owns the service."
    ),
    no_start: bool = typer.Option(
        False, "--no-start", help="Install the CLI only: register and start no daemon (e.g. before a brain import)."
    ),
):
    """Install + start NAVIG on a host over SSH — idempotent (upgrades on re-run).

    Runs the same one-liner installer + systemd service the local install uses,
    then verifies ``navig --version`` on the host. Linux/macOS hosts only.
    """
    from navig.remote_deploy import deploy_to_host

    if name is None:
        hosts = config_manager.list_hosts()
        if not hosts:
            ch.error("No hosts configured. Run 'navig host add' first.")
            raise typer.Exit(1)
        name = hosts[0] if len(hosts) == 1 else ch.prompt_choice("Deploy NAVIG to which host?", choices=hosts)

    if not dry_run:
        ch.info(f"Deploying NAVIG to '{name}' — the install can take a few minutes…")
    result = deploy_to_host(
        name,
        public_url=public_url.strip(),
        dry_run=dry_run,
        profile=profile.strip(),
        start=not no_start,
        on_progress=lambda m: ch.dim(m),
    )

    for step in result.steps:
        mark = "✓" if step.ok else "✗"
        ch.info(f"  {mark} {step.name}" + (f" — {step.detail}" if step.detail else ""))
    if result.ok and dry_run:
        ch.info(f"Dry run for '{name}' — nothing was changed.")
    elif result.ok:
        ch.success(
            f"NAVIG deployed on '{name}'.",
            details=result.version or ("no daemon started" if no_start else "service started"),
        )
    else:
        ch.error(
            f"Deploy to '{name}' did not complete.",
            details="Fix the failing step above and re-run `navig host deploy`.",
        )
        raise typer.Exit(1)


@host_app.command("add")
def host_add(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Host name"),
    from_host: str | None = typer.Option(None, "--from", help="Clone from existing host"),
):
    """Add new host configuration (interactive wizard or clone)."""
    if from_host:
        from navig.commands.host import clone_host

        ctx.obj["source_name"] = from_host
        ctx.obj["new_name"] = name
        clone_host(ctx.obj)
    else:
        from navig.commands.host import add_host

        add_host(name, ctx.obj)


@host_app.command("remove")
def host_remove(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Host name to remove"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation prompt"),
):
    """Remove a host configuration."""
    from navig.commands.host import remove_host

    # A local copy rather than mutating ctx.obj: this flag is for one call, and the
    # shared context outlives it. `remove_host` reads "yes" (its own confirm gate).
    opts = dict(ctx.obj or {})
    opts["yes"] = force or opts.get("yes", False)
    remove_host(name, opts)


@host_app.command("discover-local")
def host_discover_local(
    ctx: typer.Context,
    name: str = typer.Option(
        "localhost", "--name", "-n", help="Name for the local host configuration"
    ),
    auto_confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompts"),
    no_active: bool = typer.Option(False, "--no-active", help="Don't set as active host"),
):
    """
    Discover and configure local development environment.

    Automatically detects OS, databases, web servers, PHP, Node.js,
    Docker, and other tools installed on your local machine.

    Creates a 'localhost' host configuration that can be used for
    local development without SSH.

    Examples:
        navig host discover-local
        navig host discover-local --name my-dev
        navig host discover-local --yes --no-active
    """
    from navig.commands.local_discovery import discover_local_host

    discover_local_host(
        name=name,
        auto_confirm=auto_confirm or ctx.obj.get("yes", False),
        set_active=not no_active,
        progress=True,
        no_cache=bool(ctx.obj.get("no_cache")),
    )


@host_app.command("test")
def host_test(
    ctx: typer.Context,
    name: str | None = typer.Argument(
        None, help="Host name to test (uses active host if not specified)"
    ),
):
    """Test SSH connection to host."""
    from navig.commands.host import test_host

    if name:
        ctx.obj["host_name"] = name
    try:
        test_host(ctx.obj)
    except RuntimeError:
        raise typer.Exit(1) from None


@host_app.command("show")
def host_show(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Host name (uses active if omitted)"),
    current: bool = typer.Option(False, "--current", help="Show currently active host"),
    inspect: bool = typer.Option(False, "--inspect", help="Auto-discover host details"),
    json: bool = typer.Option(False, "--json", help="Output JSON"),
):
    """Show host information (canonical command)."""
    if json:
        ctx.obj["json"] = True
    if current:
        from navig.commands.host import show_current_host

        show_current_host(ctx.obj)
    elif inspect:
        from navig.commands.host import inspect_host

        inspect_host(ctx.obj)
    else:
        from navig.commands.host import info_host

        if name:
            ctx.obj["host_name"] = name
        info_host(ctx.obj)


@host_app.command("edit")
def host_edit(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Host name (uses active if omitted)"),
):
    """Open a host's configuration file in your editor ($EDITOR, then $VISUAL)."""
    options = dict(ctx.obj or {})
    options["host_name"] = name or config_manager.get_active_host()
    edit_host(options)


@host_app.command("all")
def host_all(
    ctx: typer.Context,
    command: str = typer.Argument(..., help="Shell command to run on all configured hosts"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt"),
    timeout: int = typer.Option(30, "--timeout", "-t", help="Per-host timeout in seconds"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON array"),
    filter_hosts: list[str] = typer.Option([], "--host", "-H", help="Limit to specific hosts (repeat for multiple)"),
):
    """Run a shell command on ALL configured hosts simultaneously.

    Results are displayed as a Rich table with host, status, latency, and output.

    Examples:
      navig host all "df -h"
      navig host all "uptime" --host web1 --host web2
      navig host all "free -m" --json
    """
    import json as _json

    from navig.remote import RemoteOperations

    hosts = filter_hosts if filter_hosts else config_manager.list_hosts()

    if not hosts:
        ch.error("No hosts configured.", "Run 'navig host add' to configure your first host.")
        raise typer.Exit(1)

    preview_cmd = command[:60] + ("..." if len(command) > 60 else "")

    # With --json, stdout carries exactly one JSON document: the preview, the
    # prompt and the progress line go to stderr so `| jq` / json.loads work.
    if not yes:
        if json_out:
            typer.echo(f"About to run on {len(hosts)} host(s): {preview_cmd}", err=True)
        else:
            ch.console.print(f"[dim]About to run on [cyan]{len(hosts)}[/cyan] host(s): [yellow]{preview_cmd}[/yellow][/dim]")
        if not typer.confirm("Proceed?", default=True, err=json_out):
            if json_out:
                typer.echo("Cancelled.", err=True)
            else:
                ch.dim("Cancelled.")
            raise typer.Exit()

    if json_out:
        typer.echo(f"Running on {len(hosts)} host(s)…", err=True)
    else:
        ch.console.print(f"[dim]Running on {len(hosts)} host(s)…[/dim]")

    remote_ops = RemoteOperations(config_manager)
    results = remote_ops.execute_command_parallel(command, hosts, timeout=timeout)

    if json_out:
        ch.raw_print(_json.dumps(results, indent=2))
        return

    table = ch.create_table(
        title=f"Fleet: {preview_cmd}",
        columns=[
            {"name": "Host", "style": "cyan"},
            {"name": "Status", "justify": "center"},
            {"name": "Latency", "style": "dim", "justify": "right"},
            {"name": "Output"},
        ],
    )

    for r in sorted(results, key=lambda x: x["host"]):
        if r["error"]:
            status_cell = "[red]✗ error[/red]"
            output_cell = r["error"][:100]
        elif r["returncode"] == 0:
            status_cell = "[green]✓ ok[/green]"
            output_cell = r["stdout"].strip()[:120]
        else:
            status_cell = f"[yellow]✗ rc={r['returncode']}[/yellow]"
            output_cell = (r["stderr"] or r["stdout"]).strip()[:120]

        table.add_row(
            r["host"],
            status_cell,
            f"{r['latency_ms']}ms",
            output_cell,
        )

    ch.print_table(table)

    ok_count = sum(1 for r in results if r["returncode"] == 0 and not r["error"])
    color = "green" if ok_count == len(results) else ("yellow" if ok_count > 0 else "red")
    ch.console.print(f"[{color}]{ok_count}/{len(results)} hosts succeeded[/{color}]")


# ============================================================================
# HOST CLOUD (Hetzner) — servers / firewall / transport-aware status
# A host carries SSH + (optionally) a Hetzner cloud identity; these verbs read
# the per-host key from the vault and surface cloud state beside the SSH hosts.
# ============================================================================


@host_app.command("servers")
def host_servers(
    ctx: typer.Context,
    json_out: bool = typer.Option(False, "--json", help="Output JSON"),
):
    """List cloud (Hetzner) servers for hosts that have a key — beside the SSH hosts."""
    import json as _json

    from navig.cloud import hetzner as hz

    hosts = config_manager.list_hosts()
    if not hosts:
        ch.error("No hosts configured.", "Run 'navig host add'.")
        raise typer.Exit(1)

    rows: list[dict[str, Any]] = []
    for h in hosts:
        cfg = config_manager.load_host_config(h) or {}
        if not hz.has_cloud(cfg):
            rows.append({"host": h, "cloud": None, "ip": cfg.get("host")})
            continue
        token = hz.token_for_host(cfg)
        if not token:
            rows.append({"host": h, "cloud": "hetzner", "error": "no vault key"})
            continue
        sid = (cfg.get("cloud_provider") or {}).get("server_id")
        try:
            srv = hz.get_server(token, sid) if sid else hz.find_server_by_ip(token, cfg.get("host", ""))
        except hz.HetznerError as e:
            rows.append({"host": h, "cloud": "hetzner", "error": str(e)})
            continue
        rows.append({
            "host": h, "cloud": "hetzner",
            "server": hz.summarize_server(srv) if srv else None,
            "error": None if srv else "server not found",
        })

    if json_out:
        ch.raw_print(_json.dumps(rows, indent=2))
        return

    table = ch.create_table(
        title="Hosts — SSH + Hetzner",
        columns=[
            {"name": "Host", "style": "cyan"},
            {"name": "Cloud"},
            {"name": "Server"},
            {"name": "Status", "justify": "center"},
            {"name": "IP", "style": "dim"},
            {"name": "Region", "style": "dim"},
        ],
    )
    for r in rows:
        if r.get("cloud") != "hetzner":
            table.add_row(r["host"], "[dim]ssh only[/dim]", "—", "—", r.get("ip") or "—", "—")
        elif r.get("error"):
            table.add_row(r["host"], "hetzner", f"[red]{r['error']}[/red]", "—", "—", "—")
        else:
            s = r["server"]
            st = s.get("status") or "?"
            color = "green" if st == "running" else "yellow" if st in ("starting", "initializing") else "red"
            table.add_row(
                r["host"], "hetzner", str(s.get("name") or s.get("id")),
                f"[{color}]{st}[/{color}]", s.get("ip") or "—", s.get("region") or "—",
            )
    ch.print_table(table)


@host_app.command("firewall")
def host_firewall(
    ctx: typer.Context,
    name: str = typer.Argument(None, help="Host name (default: active host)"),
    json_out: bool = typer.Option(False, "--json", help="Output JSON"),
):
    """Show the Hetzner Cloud firewall(s) for a host."""
    import json as _json

    from navig.cloud import hetzner as hz

    host = name or config_manager.get_active_host()
    if not host:
        ch.error("No host specified and no active host.", "navig host firewall <name>")
        raise typer.Exit(1)
    cfg = config_manager.load_host_config(host) or {}
    if not hz.has_cloud(cfg):
        ch.error(f"Host '{host}' has no Hetzner cloud identity.",
                 "Add cloud_provider.type: hetzner + credential_id to its host config.")
        raise typer.Exit(1)
    token = hz.token_for_host(cfg)
    if not token:
        ch.error("No Hetzner key in the vault for this host.", "navig vault add hetzner")
        raise typer.Exit(1)
    try:
        fws = hz.list_firewalls(token)
    except hz.HetznerError as e:
        ch.error(f"Hetzner API error: {e}")
        raise typer.Exit(1) from None
    if json_out:
        ch.raw_print(_json.dumps(fws, indent=2))
        return
    if not fws:
        ch.dim("No firewalls in this Hetzner project.")
        return
    for fw in fws:
        applied = ", ".join(
            str(r.get("server", {}).get("id")) for r in fw.get("applied_to", []) if r.get("type") == "server"
        ) or "—"
        ch.console.print(f"[bold]{fw.get('name')}[/bold] [dim](id {fw.get('id')} · servers: {applied})[/dim]")
        table = ch.create_table(columns=[
            {"name": "Dir"}, {"name": "Proto"}, {"name": "Port"}, {"name": "Sources"},
        ])
        for rule in fw.get("rules", []):
            ips = rule.get("source_ips") or rule.get("destination_ips") or []
            src = (ips[0] + (f"  +{len(ips) - 1}" if len(ips) > 1 else "")) if ips else "any"
            table.add_row(rule.get("direction", "?"), rule.get("protocol", "?"), rule.get("port") or "—", src)
        ch.print_table(table)


@host_app.command("status")
def host_status_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(None, help="Host name (default: active host)"),
):
    """Transport-aware status — probes SSH + Hetzner and shows the optimal path.

    SSH answers shell/files; the Hetzner API answers power/firewall and still
    reports 'running' (+ offers reboot) even when SSH is down.
    """
    import socket

    from navig.cloud import hetzner as hz

    host = name or config_manager.get_active_host()
    if not host:
        ch.error("No host specified and no active host.")
        raise typer.Exit(1)
    cfg = config_manager.load_host_config(host) or {}
    ip = cfg.get("host")
    port = int(cfg.get("port", 22) or 22)

    # SSH transport — a quick TCP reachability probe (no paramiko load).
    ssh_ok = False
    if ip:
        try:
            with socket.create_connection((ip, port), timeout=3):
                ssh_ok = True
        except OSError:
            ssh_ok = False

    # Hetzner transport.
    cloud_line = "[dim]no cloud identity[/dim]"
    power = None
    if hz.has_cloud(cfg):
        token = hz.token_for_host(cfg)
        if not token:
            cloud_line = "[yellow]hetzner declared, no vault key[/yellow]"
        else:
            sid = (cfg.get("cloud_provider") or {}).get("server_id")
            try:
                srv = hz.get_server(token, sid) if sid else hz.find_server_by_ip(token, ip or "")
            except hz.HetznerError as e:
                srv = None
                cloud_line = f"[red]hetzner error: {e}[/red]"
            if srv:
                s = hz.summarize_server(srv)
                power = s.get("status")
                pc = "green" if power == "running" else "red"
                cloud_line = (
                    f"hetzner · [{pc}]{power}[/{pc}] · {s.get('type')} · "
                    f"{s.get('region')} · fw:{len(s.get('firewalls') or [])}"
                )
            elif power is None and "error" not in cloud_line:
                cloud_line = "[yellow]hetzner key set, server not found[/yellow]"

    ssh_c = "green" if ssh_ok else "red"
    ch.console.print(f"[bold cyan]{host}[/bold cyan]  [dim]{ip or ''}:{port}[/dim]")
    ch.console.print(f"  SSH      [{ssh_c}]{'reachable' if ssh_ok else 'unreachable'}[/{ssh_c}]")
    ch.console.print(f"  Hetzner  {cloud_line}")
    if ssh_ok:
        ch.dim("  → best path: SSH (shell/files); Hetzner API for power/firewall")
    elif power == "running":
        ch.console.print("  [yellow]→ SSH down but server is RUNNING per Hetzner — check 'navig host firewall', or reboot via Hetzner.[/yellow]")
    elif power:
        ch.console.print(f"  [red]→ server power state: {power} — power on via Hetzner before SSH.[/red]")
    else:
        ch.dim("  → only the SSH transport is available for this host")


# ============================================================================
# HOST NESTED SUBCOMMANDS (Pillar 1: Infrastructure)
# ============================================================================

# Create nested sub-apps for host
host_monitor_app = typer.Typer(
    help="Server monitoring (resources, disk, services, network, health)",
    invoke_without_command=True,
    no_args_is_help=False,
)
host_app.add_typer(host_monitor_app, name="monitor")


@host_monitor_app.callback()
def host_monitor_callback(ctx: typer.Context):
    """Host monitoring - run without subcommand for health overview."""
    if ctx.invoked_subcommand is None:
        from navig.commands.monitoring import health_check

        health_check(ctx.obj)
        raise typer.Exit()


@host_monitor_app.command("show")
def host_monitor_show(
    ctx: typer.Context,
    resources: bool = typer.Option(False, "--resources", "-r", help="Show resource usage"),
    disk: bool = typer.Option(False, "--disk", "-d", help="Show disk space"),
    services: bool = typer.Option(False, "--services", "-s", help="Show service status"),
    network: bool = typer.Option(False, "--network", "-n", help="Show network stats"),
    threshold: int = typer.Option(80, "--threshold", "-t", help="Alert threshold percentage"),
):
    """Show monitoring information."""
    if resources:
        from navig.commands.monitoring import monitor_resources

        monitor_resources(ctx.obj)
    elif disk:
        from navig.commands.monitoring import monitor_disk

        monitor_disk(threshold, ctx.obj)
    elif services:
        from navig.commands.monitoring import monitor_services

        monitor_services(ctx.obj)
    elif network:
        from navig.commands.monitoring import monitor_network

        monitor_network(ctx.obj)
    else:
        from navig.commands.monitoring import health_check

        health_check(ctx.obj)


@host_monitor_app.command("report")
def host_monitor_report(ctx: typer.Context):
    """Generate comprehensive monitoring report."""
    from navig.commands.monitoring import generate_report

    generate_report(ctx.obj)


# Host security subcommand
host_security_app = typer.Typer(
    help="Security management (firewall, fail2ban, SSH, updates)",
    invoke_without_command=True,
    no_args_is_help=False,
)
host_app.add_typer(host_security_app, name="security")


@host_security_app.callback()
def host_security_callback(ctx: typer.Context):
    """Host security - run without subcommand for security scan."""
    if ctx.invoked_subcommand is None:
        from navig.commands.security import security_scan

        security_scan(ctx.obj)
        raise typer.Exit()


@host_security_app.command("show")
def host_security_show(
    ctx: typer.Context,
    firewall: bool = typer.Option(False, "--firewall", "-f", help="Show firewall status"),
    fail2ban: bool = typer.Option(False, "--fail2ban", "-b", help="Show fail2ban status"),
    ssh: bool = typer.Option(False, "--ssh", "-s", help="Show SSH audit"),
    updates: bool = typer.Option(False, "--updates", "-u", help="Show security updates"),
    connections: bool = typer.Option(False, "--connections", "-c", help="Show network connections"),
):
    """Show security information."""
    if firewall:
        from navig.commands.security import firewall_status

        firewall_status(ctx.obj)
    elif fail2ban:
        from navig.commands.security import fail2ban_status

        fail2ban_status(ctx.obj)
    elif ssh:
        from navig.commands.security import ssh_audit

        ssh_audit(ctx.obj)
    elif updates:
        from navig.commands.security import check_security_updates

        check_security_updates(ctx.obj)
    elif connections:
        from navig.commands.security import audit_connections

        audit_connections(ctx.obj)
    else:
        from navig.commands.security import security_scan

        security_scan(ctx.obj)


@host_security_app.command("edit")
def host_security_edit(
    ctx: typer.Context,
    firewall: bool = typer.Option(False, "--firewall", "-f", help="Edit firewall rules"),
    port: int | None = typer.Option(None, "--port", "-p", help="Port number"),
    protocol: str = typer.Option("tcp", "--protocol", help="Protocol (tcp/udp)"),
    allow_from: str = typer.Option("any", "--from", help="IP address or subnet"),
    add: bool = typer.Option(False, "--add", help="Add a rule"),
    remove: bool = typer.Option(False, "--remove", "-r", help="Remove a rule"),
    enable: bool = typer.Option(False, "--enable", help="Enable firewall"),
    disable: bool = typer.Option(False, "--disable", help="Disable firewall"),
    unban: str | None = typer.Option(None, "--unban", help="Unban IP address from fail2ban"),
    jail: str | None = typer.Option(None, "--jail", "-j", help="Jail name for fail2ban"),
):
    """Edit security settings."""
    if firewall:
        if enable:
            from navig.commands.security import firewall_enable

            firewall_enable(ctx.obj)
        elif disable:
            from navig.commands.security import firewall_disable

            firewall_disable(ctx.obj)
        elif add and port:
            from navig.commands.security import firewall_add_rule

            firewall_add_rule(port, protocol, allow_from, ctx.obj)
        elif remove and port:
            from navig.commands.security import firewall_remove_rule

            firewall_remove_rule(port, protocol, ctx.obj)
        elif add or remove:
            ch.error("Specify the port: --port <number>")
            raise typer.Exit(1)
        else:
            # `--firewall` alone used to fall through every branch: nothing ran, exit 0.
            ch.error("Specify a firewall action: --add, --remove, --enable or --disable")
            raise typer.Exit(1)
    elif unban:
        from navig.commands.security import fail2ban_unban

        fail2ban_unban(unban, jail, ctx.obj)
    else:
        ch.error("Specify what to edit: --firewall or --unban")
        raise typer.Exit(1)


# Host maintenance subcommand
host_maintenance_app = typer.Typer(
    help="System maintenance (updates, cleaning, log rotation)",
    invoke_without_command=True,
    no_args_is_help=False,
)
host_app.add_typer(host_maintenance_app, name="maintenance")


@host_maintenance_app.callback()
def host_maintenance_callback(ctx: typer.Context):
    """Host maintenance - run without subcommand for system info."""
    if ctx.invoked_subcommand is None:
        from navig.commands.maintenance import system_info

        system_info(ctx.obj)
        raise typer.Exit()


@host_maintenance_app.command("show")
def host_maintenance_show(
    ctx: typer.Context,
    info: bool = typer.Option(False, "--info", "-i", help="Show system information"),
    disk: bool = typer.Option(False, "--disk", "-d", help="Show disk usage"),
    memory: bool = typer.Option(False, "--memory", "-m", help="Show memory usage"),
):
    """Show system maintenance information."""
    if disk:
        from navig.commands.monitoring import monitor_disk

        monitor_disk(80, ctx.obj)
    elif memory:
        from navig.commands.monitoring import monitor_resources

        monitor_resources(ctx.obj)
    else:
        from navig.commands.maintenance import system_info

        system_info(ctx.obj)


@host_maintenance_app.command("run")
def host_maintenance_run(
    ctx: typer.Context,
    update: bool = typer.Option(False, "--update", "-u", help="Update system packages"),
    clean: bool = typer.Option(False, "--clean", "-c", help="Clean package cache"),
    rotate_logs: bool = typer.Option(False, "--rotate-logs", "-r", help="Rotate log files"),
    cleanup_temp: bool = typer.Option(False, "--cleanup-temp", "-t", help="Clean temp files"),
    all: bool = typer.Option(False, "--all", "-a", help="Full maintenance"),
    reboot: bool = typer.Option(False, "--reboot", help="Reboot server"),
):
    """Run system maintenance operations."""
    if update:
        from navig.commands.maintenance import update_packages

        update_packages(ctx.obj)
    elif clean:
        from navig.commands.maintenance import clean_packages

        clean_packages(ctx.obj)
    elif rotate_logs:
        from navig.commands.maintenance import rotate_logs as rotate_logs_func

        rotate_logs_func(ctx.obj)
    elif cleanup_temp:
        from navig.commands.maintenance import cleanup_temp as cleanup_temp_func

        cleanup_temp_func(ctx.obj)
    elif all:
        from navig.commands.maintenance import system_maintenance

        system_maintenance(ctx.obj)
    elif reboot:
        from navig.commands.remote import run_remote_command

        if ctx.obj.get("yes") or typer.confirm("Are you sure you want to reboot the server?"):
            run_remote_command("sudo reboot", ctx.obj)
    else:
        ch.error(
            "Specify an action: --update, --clean, --rotate-logs, --cleanup-temp, --all, --reboot"
        )
        raise typer.Exit(1)


@host_maintenance_app.command("update")
def host_maintenance_update(ctx: typer.Context):
    """Update system packages."""
    from navig.commands.maintenance import update_packages

    update_packages(ctx.obj)


@host_maintenance_app.command("clean")
def host_maintenance_clean(ctx: typer.Context):
    """Clean package cache and orphans."""
    from navig.commands.maintenance import clean_packages

    clean_packages(ctx.obj)


@host_maintenance_app.command("install")
def host_maintenance_install(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Package or command to install"),
):
    """Install a package on the remote host."""
    from navig.commands.remote import install_remote_package

    install_remote_package(package, ctx.obj)


@host_maintenance_app.command("restart")
def host_maintenance_restart(
    ctx: typer.Context,
    service: str = typer.Argument(
        ..., help="Service to restart (systemd unit, launchd label or Windows service)"
    ),
):
    """Restart a service on the host with its own service manager."""
    from navig.commands.monitoring import restart_remote_service

    restart_remote_service(service, ctx.obj)


# ============================================================================
# HOST LOCK — stop two agent sessions mutating the same server at once
# ============================================================================

host_lock_app = typer.Typer(
    help="Per-host advisory lock (multi-agent safety)",
    invoke_without_command=True,
    no_args_is_help=False,
)
host_app.add_typer(host_lock_app, name="lock")


@host_lock_app.callback()
def host_lock_callback(ctx: typer.Context):
    """Show lock status when called without a subcommand."""
    ctx.ensure_object(dict)
    if ctx.invoked_subcommand is None:
        host_lock_status(ctx, host=None, json_out=False)


def _lock_target(host: str | None) -> str:
    """The host a lock command applies to — explicit arg, else the active host."""
    if host:
        return host
    config_manager = get_config_manager()
    active = config_manager.get_active_host()
    if not active:
        ch.error(
            "No active host.",
            "pass a host name, or select one with 'navig host use <name>'.",
        )
        raise typer.Exit(1)
    return active if isinstance(active, str) else str(active)


@host_lock_app.command("status")
def host_lock_status(
    ctx: typer.Context,
    host: str = typer.Argument(None, help="Host (default: active host)"),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output"),
):
    """Show who currently holds the lock for a host."""
    from navig.core import host_lock

    target = _lock_target(host)
    st = host_lock.lock_state(host_lock.read_lock(target))

    if json_out:
        import json as _json

        typer.echo(
            _json.dumps(
                {
                    "host": target,
                    "state": st.state,
                    "age_minutes": st.age_minutes,
                    "session": st.session,
                    "user": st.user,
                    "machine": st.machine,
                    "command": st.command,
                    "claimed_at": st.claimed_at,
                    "kind": st.kind,
                    "ttl_minutes": st.ttl_minutes,
                    "me": host_lock.session_id(),
                    "identity_quality": host_lock.identity_quality(),
                    "mode": host_lock.mode(),
                },
                indent=2,
            )
        )
        raise typer.Exit(2 if st.blocking else 0)

    if st.state == "free":
        ch.success(f"host lock: free — {target}")
    elif st.state == "mine":
        ch.success(f"host lock: held by THIS session — {target} (for {st.age_minutes}m)")
    elif st.state == "stale":
        why = (
            f"session {st.session} has ended (its process is gone); last active {st.age_minutes}m ago"
            if st.reason == "session ended"
            else f"session {st.session} last active {st.age_minutes}m ago (TTL {st.ttl_minutes or host_lock.LOCK_TTL_MINUTES}m, {st.kind or 'explicit'} claim)"
        )
        ch.warning(f"host lock: stale — {target}", f"{why}; it will be taken over automatically.")
    else:
        ch.warning(f"host lock: HELD BY ANOTHER SESSION — {target}", host_lock.describe(st, target))

    if host_lock.identity_quality() == "weak":
        ch.dim(
            "identity is weak (no NAVIG_SESSION_ID): two agents under the same account "
            "look like one session, so conflicts cannot be detected. Export "
            "NAVIG_SESSION_ID=<something-unique> per session."
        )


@host_lock_app.command("acquire")
def host_lock_acquire(
    ctx: typer.Context,
    host: str = typer.Argument(None, help="Host (default: active host)"),
    note: str = typer.Option(None, "--note", help="What this session is doing"),
    force: bool = typer.Option(False, "--force", help="Take over a lock held by another session"),
):
    """Claim the lock for a host (also refreshes an existing claim)."""
    from navig.core import host_lock

    target = _lock_target(host)
    with host_lock.exclusive(target):
        st = host_lock.lock_state(host_lock.read_lock(target))
        if not st.blocking or force:
            host_lock.claim(target, note or "navig host lock acquire", kind="explicit")
    if st.blocking and not force:
        ch.error(
            f"Cannot acquire — {target} is locked by another session.",
            host_lock.describe(st, target)
            + "\n\nWait for it to finish (locks expire after "
            f"{st.ttl_minutes or host_lock.LOCK_TTL_MINUTES}m of inactivity), or --force if that session is dead.",
        )
        raise typer.Exit(2)

    ch.success(f"host lock acquired — {target} (explicit: frees after {host_lock.LOCK_TTL_MINUTES}m idle)")


@host_lock_app.command("release")
def host_lock_release(
    ctx: typer.Context,
    host: str = typer.Argument(None, help="Host (default: active host)"),
    force: bool = typer.Option(False, "--force", help="Release even if another session holds it"),
):
    """Release the lock for a host."""
    from navig.core import host_lock

    target = _lock_target(host)
    ok, reason = host_lock.release(target, force=force)
    if ok:
        ch.success(f"host lock released — {target} ({reason})")
    else:
        ch.error(f"Not released — {target}", reason)
        raise typer.Exit(2)
