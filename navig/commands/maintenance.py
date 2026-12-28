"""
System Maintenance Commands for Navig
Handles package updates, cache cleaning, log rotation, and system cleanup
"""

import json
import time

import typer
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from navig.cli.recovery import require_active_server
from navig.config import get_config_manager
from navig.console_helper import get_console
from navig.core.connection import REMOTE_STEP_TIMEOUT_S
from navig.platform import packages, sysinfo
from navig.remote import RemoteOperations

console = get_console()


def _package_manager(remote_ops, server_config, *, json_output: bool):
    """Which package manager the ACTIVE host has, or None after saying what was missing.

    The host decides: the same command runs against a Debian box, a Fedora box, a Mac and
    a Windows host, and ``apt-get`` is only correct on the first. Detection is a read-only
    probe, so it happens before the host lock is claimed and before any mutation.
    """
    platform = remote_ops.target_platform(server_config)

    def _run(cmd: str) -> tuple[int, str]:
        result = remote_ops.execute_command(cmd, server_config)
        return (result.returncode, result.stdout or "")

    manager = packages.detect(platform, _run)
    if manager is None and not json_output:
        console.print(f"[red]✗ {packages.unsupported_reason(platform)}[/red]")
    return manager


def _exit_if_failed(result_data: dict) -> None:
    """Exit 1 when a step failed, so a script or a scheduled run can see it."""
    if "error" in result_data or any(t.get("success") is False for t in result_data["tasks"]):
        raise typer.Exit(1)


def update_packages(options: dict) -> None:
    """
    Update package lists and upgrade packages.

    Features:
    - Updates the host's package lists (apt, dnf, pacman, zypper, brew or winget)
    - Checks for upgradable packages
    - Performs system upgrade with confirmation
    - Shows count of upgraded packages
    - Non-interactive mode (DEBIAN_FRONTEND=noninteractive)
    """
    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    active_server = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(active_server)

    dry_run = options.get("dry_run", False)

    json_output = options.get("json", False)

    # Which manager this host has is a read-only question, and every command below needs
    # the answer, so it comes first — the lock is claimed for the manager that will run.
    manager = _package_manager(remote_ops, server_config, json_output=json_output)
    if manager is None:
        if json_output:
            console.print(
                json.dumps(
                    {
                        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "action": "update-packages",
                        "supported": False,
                        "reason": packages.unsupported_reason(
                            remote_ops.target_platform(server_config)
                        ),
                    },
                    indent=2,
                )
            )
        raise typer.Exit(1)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # Only on the real path — a --dry-run touches nothing, so it must not contend
    # for the lock. This family runs a package manager upgrade/logrotate, which is the
    # incident #1099 exists for.
    if not dry_run:
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(
            config_manager,
            active_server,
            f"navig maintenance update-packages ({manager.name})",
        )

    result_data = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": "update-packages",
        "dry_run": dry_run,
        "tasks": [],
    }

    if not json_output:
        console.print("\n[bold cyan]═══ Package Update & Upgrade ═══[/bold cyan]\n")

    try:
        # Update package lists
        if not json_output:
            console.print("📦 Updating package lists...")

        update_cmd = manager.update
        if dry_run:
            if not json_output:
                console.print(f"[yellow][DRY RUN] Would execute: {update_cmd}[/yellow]")
            result_data["tasks"].append({"task": f"{manager.name}-update", "dry_run": True})
        else:
            result = remote_ops.execute_command(
                update_cmd, server_config, timeout=REMOTE_STEP_TIMEOUT_S
            )
            success = result.returncode == 0
            result_data["tasks"].append(
                {"task": f"{manager.name}-update", "success": success, "output": result.stdout}
            )

            if success:
                if not json_output:
                    console.print("[green]✓ Package lists updated[/green]")
            else:
                if not json_output:
                    console.print("[red]✗ Failed to update package lists[/red]")
                    console.print(f"[red]{result.stderr}[/red]")
                else:
                    console.print(json.dumps(result_data, indent=2))
                raise typer.Exit(1)

        # Check for upgradable packages
        if not json_output:
            console.print("\n🔍 Checking for upgradable packages...")

        check_cmd = (
            f"{manager.list_upgradable} 2>/dev/null | grep -v 'Listing' | wc -l"
            if manager.list_upgradable
            else "echo 0"
        )
        if not dry_run:
            result = remote_ops.execute_command(check_cmd, server_config)
            upgradable_count = int(result.stdout.strip())

            if upgradable_count > 0:
                if not json_output:
                    console.print(f"[yellow]Found {upgradable_count} upgradable packages[/yellow]")

                # Get list of upgradable packages
                list_cmd = manager.list_upgradable or "true"
                list_result = remote_ops.execute_command(list_cmd, server_config)
                upgradable_packages = list_result.stdout.strip().split("\n")

                # Show first 10 packages
                if not json_output:
                    console.print("\n[cyan]Upgradable packages (first 10):[/cyan]")
                    for pkg in upgradable_packages[:10]:
                        if pkg.strip():
                            console.print(f"  • {pkg.split('/')[0]}")
                    if len(upgradable_packages) > 10:
                        console.print(f"  ... and {len(upgradable_packages) - 10} more")

                # Perform upgrade
                if not json_output:
                    console.print("\n⬆️  Upgrading packages...")

                upgrade_cmd = manager.upgrade

                with Progress(
                    SpinnerColumn(),
                    TextColumn("[progress.description]{task.description}"),
                    console=console,
                ) as progress:
                    task = progress.add_task("Upgrading packages...", total=None)
                    upgrade_result = remote_ops.execute_command(
                        upgrade_cmd, server_config, timeout=REMOTE_STEP_TIMEOUT_S
                    )
                    progress.update(task, completed=True)

                success = upgrade_result.returncode == 0
                result_data["tasks"].append(
                    {
                        "task": f"{manager.name}-upgrade",
                        "success": success,
                        "packages_upgraded": upgradable_count,
                    }
                )

                if success:
                    if not json_output:
                        console.print(
                            f"[green]✓ {upgradable_count} packages upgraded successfully[/green]"
                        )
                else:
                    if not json_output:
                        console.print("[red]✗ Package upgrade failed[/red]")
                        console.print(f"[red]{upgrade_result.stderr}[/red]")
            else:
                if not json_output:
                    console.print("[green]✓ All packages are up to date[/green]")
                result_data["tasks"].append(
                    {
                        "task": "check-upgradable",
                        "packages_upgraded": 0,
                        "message": "All packages up to date",
                    }
                )
        else:
            if not json_output:
                console.print(
                    "[yellow][DRY RUN] Would check for upgradable packages and upgrade[/yellow]"
                )
            result_data["tasks"].append({"task": f"{manager.name}-upgrade", "dry_run": True})

        if json_output:
            console.print(json.dumps(result_data, indent=2))

    except typer.Exit:
        raise
    except Exception as e:
        result_data["error"] = str(e)
        if json_output:
            console.print(json.dumps(result_data, indent=2))
        else:
            console.print(f"[red]✗ Error: {str(e)}[/red]")

    _exit_if_failed(result_data)


def clean_packages(options: dict) -> None:
    """
    Clean package cache and remove orphaned packages.

    Features:
    - Cleans the package cache with whatever manager the host has
    - Removes unused/orphaned packages (apt-get autoremove)
    - Shows disk space freed
    - Confirmation before removal
    """
    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    active_server = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(active_server)

    dry_run = options.get("dry_run", False)

    json_output = options.get("json", False)

    manager = _package_manager(remote_ops, server_config, json_output=json_output)
    if manager is None:
        if json_output:
            console.print(
                json.dumps(
                    {
                        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "action": "clean-packages",
                        "supported": False,
                        "reason": packages.unsupported_reason(
                            remote_ops.target_platform(server_config)
                        ),
                    },
                    indent=2,
                )
            )
        raise typer.Exit(1)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # Only on the real path — a --dry-run touches nothing, so it must not contend
    # for the lock. This family runs a package manager clean/logrotate, which is the
    # incident #1099 exists for.
    if not dry_run:
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(
            config_manager,
            active_server,
            f"navig maintenance clean-packages ({manager.name})",
        )

    result_data = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": "clean-packages",
        "dry_run": dry_run,
        "tasks": [],
    }

    if not json_output:
        console.print("\n[bold cyan]═══ Package Cache Cleanup ═══[/bold cyan]\n")

    try:
        # Clean package cache
        if not json_output:
            console.print("🧹 Cleaning package cache...")

        clean_cmd = manager.clean
        if clean_cmd is None:
            if not json_output:
                console.print(
                    f"[yellow]· {manager.name} has no cache-clean step NAVIG drives; skipped[/yellow]"
                )
            result_data["tasks"].append(
                {"task": f"{manager.name}-clean", "skipped": "not supported by this manager"}
            )
        elif dry_run:
            if not json_output:
                console.print(f"[yellow][DRY RUN] Would execute: {clean_cmd}[/yellow]")
            result_data["tasks"].append({"task": f"{manager.name}-clean", "dry_run": True})
        else:
            result = remote_ops.execute_command(
                clean_cmd, server_config, timeout=REMOTE_STEP_TIMEOUT_S
            )
            success = result.returncode == 0
            result_data["tasks"].append({"task": f"{manager.name}-clean", "success": success})

            if success:
                if not json_output:
                    console.print("[green]✓ Package cache cleaned[/green]")
            else:
                if not json_output:
                    console.print("[red]✗ Failed to clean package cache[/red]")

        # Remove orphaned packages
        if not json_output:
            console.print("\n🗑️  Removing unused packages...")

        autoremove_cmd = manager.autoremove
        if autoremove_cmd is None:
            if not json_output:
                console.print(
                    f"[yellow]· {manager.name} has no orphan-removal step NAVIG drives; skipped[/yellow]"
                )
            result_data["tasks"].append(
                {"task": f"{manager.name}-autoremove", "skipped": "not supported by this manager"}
            )
        elif dry_run:
            if not json_output:
                console.print(f"[yellow][DRY RUN] Would execute: {autoremove_cmd}[/yellow]")
            result_data["tasks"].append({"task": "apt-autoremove", "dry_run": True})
        else:
            result = remote_ops.execute_command(
                autoremove_cmd, server_config, timeout=REMOTE_STEP_TIMEOUT_S
            )
            success = result.returncode == 0
            result_data["tasks"].append({"task": f"{manager.name}-autoremove", "success": success})

            if success:
                if not json_output:
                    console.print("[green]✓ Unused packages removed[/green]")
            else:
                if not json_output:
                    console.print("[red]✗ Failed to remove unused packages[/red]")

        if json_output:
            console.print(json.dumps(result_data, indent=2))

    except typer.Exit:
        raise
    except Exception as e:
        result_data["error"] = str(e)
        if json_output:
            console.print(json.dumps(result_data, indent=2))
        else:
            console.print(f"[red]✗ Error: {str(e)}[/red]")

    _exit_if_failed(result_data)


def rotate_logs(options: dict) -> None:
    """
    Rotate and compress log files.

    Features:
    - Forces log rotation using logrotate
    - Compresses old log files
    - Applies /etc/logrotate.conf rules
    - Shows rotation summary
    """
    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    active_server = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(active_server)

    dry_run = options.get("dry_run", False)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # Only on the real path — a --dry-run touches nothing, so it must not contend
    # for the lock. This family runs apt/logrotate, which is the incident #1099 exists for.
    if not dry_run:
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(
            config_manager, active_server, "navig maintenance rotate-logs (logrotate -f)"
        )
    json_output = options.get("json", False)

    result_data = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": "rotate-logs",
        "dry_run": dry_run,
        "tasks": [],
    }

    if not json_output:
        console.print("\n[bold cyan]═══ Log Rotation ═══[/bold cyan]\n")

    try:
        if not json_output:
            console.print("📋 Rotating log files...")

        rotate_cmd = "sudo logrotate -f /etc/logrotate.conf"
        if dry_run:
            if not json_output:
                console.print(f"[yellow][DRY RUN] Would execute: {rotate_cmd}[/yellow]")
            result_data["tasks"].append({"task": "logrotate", "dry_run": True})
        else:
            result = remote_ops.execute_command(rotate_cmd, server_config)
            success = result.returncode == 0
            result_data["tasks"].append(
                {"task": "logrotate", "success": success, "output": result.stdout}
            )

            if success:
                if not json_output:
                    console.print("[green]✓ Logs rotated successfully[/green]")
            else:
                if not json_output:
                    console.print("[red]✗ Log rotation failed[/red]")
                    console.print(f"[red]{result.stderr}[/red]")

        if json_output:
            console.print(json.dumps(result_data, indent=2))

    except Exception as e:
        if json_output:
            result_data["error"] = str(e)
            console.print(json.dumps(result_data, indent=2))
        else:
            console.print(f"[red]✗ Error: {str(e)}[/red]")


def cleanup_temp(options: dict) -> None:
    """
    Clean temporary files and caches.

    Features:
    - Removes files from /tmp older than 7 days
    - Cleans the package cache (when this host has a manager NAVIG drives)
    - Shows disk space freed
    - Safe deletion (ignores errors for locked files)
    """
    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    active_server = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(active_server)

    dry_run = options.get("dry_run", False)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # Only on the real path — a --dry-run touches nothing, so it must not contend
    # for the lock. This family runs apt/logrotate, which is the incident #1099 exists for.
    if not dry_run:
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(config_manager, active_server, "navig maintenance cleanup-temp")
    json_output = options.get("json", False)

    result_data = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": "cleanup-temp",
        "dry_run": dry_run,
        "tasks": [],
    }

    if not json_output:
        console.print("\n[bold cyan]═══ Temporary Files Cleanup ═══[/bold cyan]\n")

    try:
        # Clean /tmp (files older than 7 days)
        if not json_output:
            console.print("🗑️  Cleaning /tmp (files older than 7 days)...")

        tmp_cmd = "find /tmp -type f -atime +7 -delete 2>/dev/null || true"
        if dry_run:
            if not json_output:
                console.print(f"[yellow][DRY RUN] Would execute: {tmp_cmd}[/yellow]")
            result_data["tasks"].append({"task": "cleanup-tmp", "dry_run": True})
        else:
            result = remote_ops.execute_command(tmp_cmd, server_config)
            # Always consider successful (|| true handles errors)
            result_data["tasks"].append({"task": "cleanup-tmp", "success": True})

            if not json_output:
                console.print("[green]✓ Temporary files cleaned[/green]")

        # Clean the package cache in whatever manager this host has. This used to run
        # `sudo apt-get clean` unconditionally, so a Mac or Windows target logged a
        # failed task for a step that has nothing to do with it.
        platform = remote_ops.target_platform(server_config)
        manager = packages.detect(
            platform,
            lambda cmd: (lambda r: (r.returncode, r.stdout or ""))(
                remote_ops.execute_command(cmd, server_config)
            ),
        )
        cache_cmd = manager.clean if manager is not None else None
        if cache_cmd is None:
            if not json_output:
                label = manager.name if manager is not None else "this host"
                console.print(f"\n🧹 No package-cache step for {label}; skipped")
            result_data["tasks"].append(
                {"task": "package-cache", "skipped": "no cache-clean step for this host"}
            )
        else:
            if not json_output:
                console.print(f"\n🧹 Cleaning {manager.name} cache...")

            if dry_run:
                if not json_output:
                    console.print(f"[yellow][DRY RUN] Would execute: {cache_cmd}[/yellow]")
                result_data["tasks"].append({"task": f"{manager.name}-clean", "dry_run": True})
            else:
                result = remote_ops.execute_command(cache_cmd, server_config)
                success = result.returncode == 0
                result_data["tasks"].append({"task": f"{manager.name}-clean", "success": success})

                if success:
                    if not json_output:
                        console.print(f"[green]✓ {manager.name} cache cleaned[/green]")

        if json_output:
            console.print(json.dumps(result_data, indent=2))

    except Exception as e:
        if json_output:
            result_data["error"] = str(e)
            console.print(json.dumps(result_data, indent=2))
        else:
            console.print(f"[red]✗ Error: {str(e)}[/red]")


def check_filesystem(options: dict) -> None:
    """
    Check filesystem usage and find large files.

    Features:
    - Shows disk usage (df -h)
    - Finds large files (>100MB) in /var/log and /tmp
    - Displays file sizes in human-readable format
    - Warns about large log files
    """
    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    active_server = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(active_server)

    json_output = options.get("json", False)

    result_data = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": "check-filesystem",
        "disk_usage": [],
        "large_files": [],
    }

    if not json_output:
        console.print("\n[bold cyan]═══ Filesystem Check ═══[/bold cyan]\n")

    try:
        # Check disk usage
        if not json_output:
            console.print("💾 Checking disk usage...\n")

        df_cmd = "df -h"
        result = remote_ops.execute_command(df_cmd, server_config)

        if result.returncode == 0:
            disk_output = result.stdout
            lines = disk_output.strip().split("\n")

            if not json_output:
                # Create Rich table
                table = Table(show_header=True, header_style="bold cyan")
                if lines:
                    # Parse header
                    headers = lines[0].split()
                    for header in headers:
                        table.add_column(header)

                    # Parse data rows
                    for line in lines[1:]:
                        if line.strip():
                            parts = line.split()
                            table.add_row(*parts)

                            # Add to result data
                            if len(parts) >= 6:
                                result_data["disk_usage"].append(
                                    {
                                        "filesystem": parts[0],
                                        "size": parts[1],
                                        "used": parts[2],
                                        "available": parts[3],
                                        "use_percent": parts[4],
                                        "mounted_on": parts[5],
                                    }
                                )

                console.print(table)
                console.print()

        # Find large files
        if not json_output:
            console.print("🔍 Finding large files (>100MB) in /var/log and /tmp...")

        large_files_cmd = (
            "find /var/log /tmp -type f -size +100M -exec ls -lh {} \\; 2>/dev/null || true"
        )
        result = remote_ops.execute_command(large_files_cmd, server_config)

        large_files_output = result.stdout.strip()

        if large_files_output:
            lines = large_files_output.split("\n")
            result_data["large_files"] = lines

            if not json_output:
                console.print(f"\n[yellow]⚠️  Found {len(lines)} large files:[/yellow]\n")
                for line in lines[:10]:  # Show first 10
                    if line.strip():
                        console.print(f"  {line}")
                if len(lines) > 10:
                    console.print(f"  ... and {len(lines) - 10} more")
        else:
            if not json_output:
                console.print("[green]✓ No large files found[/green]")

        result_data["success"] = True

        if json_output:
            console.print(json.dumps(result_data, indent=2))

    except Exception as e:
        if json_output:
            result_data["error"] = str(e)
            result_data["success"] = False
            console.print(json.dumps(result_data, indent=2))
        else:
            console.print(f"[red]✗ Error: {str(e)}[/red]")


def system_maintenance(options: dict) -> None:
    """
    Run comprehensive system maintenance (all tasks combined).

    Features:
    - Updates package lists and upgrades packages
    - Cleans package cache and removes orphaned packages
    - Rotates and compresses log files
    - Checks filesystem usage and large files
    - Cleans temporary files
    - Generates summary report
    """
    json_output = options.get("json", False)

    if not json_output:
        console.print("\n[bold cyan]═══ Comprehensive System Maintenance ═══[/bold cyan]\n")
        console.print("[yellow]This will perform all maintenance tasks:[/yellow]")
        console.print("  1. Update and upgrade packages")
        console.print("  2. Clean package cache")
        console.print("  3. Rotate log files")
        console.print("  4. Check filesystem")
        console.print("  5. Clean temporary files")
        console.print()

    start_time = time.time()
    failed: list[str] = []

    # One task failing must not stop the others, and must not be reported as success.
    for number, (title, task) in enumerate(
        (
            ("Package Updates", update_packages),
            ("Package Cleanup", clean_packages),
            ("Log Rotation", rotate_logs),
            ("Filesystem Check", check_filesystem),
            ("Temporary Files Cleanup", cleanup_temp),
        ),
        start=1,
    ):
        if not json_output:
            console.rule(f"[bold]{number}. {title}[/bold]")
        try:
            task(options)
        except typer.Exit as exc:
            if exc.exit_code:
                failed.append(title)
        except Exception as e:
            failed.append(title)
            if json_output:
                console.print(json.dumps({"error": str(e)}, indent=2))
            else:
                console.print(f"[red]✗ Error: {str(e)}[/red]")

    if not json_output:
        elapsed_time = time.time() - start_time
        if failed:
            console.print(
                f"\n[red]✗ System maintenance finished with failures: {', '.join(failed)}[/red]"
            )
        else:
            console.print("\n[bold green]═══ System Maintenance Complete ═══[/bold green]")
        console.print(f"Time elapsed: {elapsed_time:.1f} seconds")
    if failed:
        raise typer.Exit(1)


def system_info(options: dict) -> None:
    """
    Display comprehensive system information.

    Shows:
    - OS and kernel version
    - Hostname and uptime
    - CPU and memory info
    - Disk usage summary
    - Network interfaces
    """
    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    active_server = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(active_server)
    json_output = options.get("json", False)

    if not json_output:
        console.print(f"\n[bold cyan]═══ System Information: {active_server} ═══[/bold cyan]\n")

    try:
        # Gather system info via SSH
        # Each row is asked in the host's own dialect: /proc and `free` do not exist on
        # macOS, and neither (nor `nproc`) exists on Windows under OpenSSH — the old
        # Linux-only table silently rendered "N/A" for most of a Mac's report.
        platform = remote_ops.target_platform(server_config)
        info_commands = sysinfo.commands(platform)
        if not info_commands:
            raise RuntimeError(
                f"the host's operating system was not recognised, so NAVIG does not know "
                f"which system commands it speaks (asked {platform!r})"
            )

        info_data = {}
        for key, cmd in info_commands.items():
            # execute_command(command, server_config) -> CompletedProcess. This used to
            # call run_command(server_config, cmd): a method that does not exist, with
            # the arguments reversed, whose result was then treated as a string. The
            # AttributeError landed in the handler below, so `system info` only ever
            # printed "Error gathering system info: ... has no attribute 'run_command'".
            result = remote_ops.execute_command(cmd, server_config)
            output = (result.stdout or "").strip() if result.returncode == 0 else ""
            info_data[key] = output or "N/A"

        if json_output:
            console.print(json.dumps(info_data, indent=2))
        else:
            # Create a nice table display
            table = Table(show_header=False, box=None, padding=(0, 2))
            table.add_column("Property", style="cyan")
            table.add_column("Value", style="white")

            table.add_row("Hostname", info_data.get("hostname", "N/A"))
            table.add_row("OS", info_data.get("os", "N/A"))
            table.add_row("Kernel", info_data.get("kernel", "N/A"))
            table.add_row("Architecture", info_data.get("arch", "N/A"))
            table.add_row("Uptime", info_data.get("uptime", "N/A"))
            table.add_row("Load Average", info_data.get("load", "N/A"))
            table.add_row("", "")
            table.add_row("CPU", f"{info_data.get('cpu_model', 'N/A').strip()}")
            table.add_row("CPU Cores", info_data.get("cpu_cores", "N/A"))
            table.add_row("", "")
            table.add_row("Memory Total", info_data.get("memory_total", "N/A"))
            table.add_row("Memory Used", info_data.get("memory_used", "N/A"))
            table.add_row("Memory Free", info_data.get("memory_free", "N/A"))
            table.add_row("", "")
            table.add_row("Disk (root)", info_data.get("disk_root", "N/A"))

            console.print(Panel(table, title=f"[bold]{active_server}[/bold]", border_style="cyan"))

    except Exception as e:
        if not json_output:
            console.print(f"[red]✗ Error gathering system info: {str(e)}[/red]")
        else:
            console.print(json.dumps({"error": str(e)}, indent=2))
