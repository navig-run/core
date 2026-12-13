"""Advanced File Operation Commands - SECURE VERSION WITH COMMAND INJECTION PROTECTION"""

import json
import shlex  # CRITICAL: Import shlex for secure shell escaping
from pathlib import Path
from typing import Any

import typer

from navig import console_helper as ch


def delete_file_cmd(remote: str, options: dict[str, Any]):
    """Delete remote file or directory.

    Args:
        remote: Remote path to delete
        options: Command options (app, recursive, force, dry_run, json)
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_server  # noqa: PLC0415

    server_name = require_active_server(options, config_manager)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # A --dry-run preview mutates nothing, so it must not hold the host lock either.
    if not options.get("dry_run"):
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(config_manager, server_name, f"navig file remove: {remote}")

    server_config = config_manager.load_server_config(server_name)

    # SECURITY: Quote remote path to prevent command injection
    remote_quoted = shlex.quote(remote)

    # Check if path exists
    check_cmd = f"test -e {remote_quoted} && echo 'exists' || echo 'not_found'"
    result = remote_ops.execute_command(check_cmd, server_config)

    if "not_found" in result.stdout:
        msg = f"Path not found: {remote}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": False, "error": msg}))
        else:
            ch.error(msg)
        raise typer.Exit(2)

    # Determine if directory
    is_dir_cmd = f"test -d {remote_quoted} && echo 'dir' || echo 'file'"
    result = remote_ops.execute_command(is_dir_cmd, server_config)
    is_directory = "dir" in result.stdout

    # Build delete command
    if is_directory:
        if not options.get("recursive"):
            msg = "Use --recursive to delete directories"
            if options.get("json"):
                ch.raw_print(json.dumps({"success": False, "error": msg}))
            else:
                ch.error(msg)
            raise typer.Exit(1)
        delete_cmd = f"rm -rf {remote_quoted}"
    else:
        delete_cmd = f"rm -f {remote_quoted}"

    # Dry run mode
    if options.get("dry_run"):
        msg = f"Would delete: {remote} ({'directory' if is_directory else 'file'})"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "dry_run": True, "action": delete_cmd}))
        else:
            ch.info(f"[DRY RUN] {msg}")
        return True

    # Confirm unless forced
    if not options.get("force"):
        if not options.get("json"):
            if not ch.confirm_action(f"Delete {remote}?"):
                msg = "Cancelled."
                ch.warning(msg)
                return False
        else:
            # JSON mode: always require --force. This is a usage FAILURE (the delete cannot
            # proceed), so exit non-zero like every other JSON-mode error in this module — a
            # `{"success": false}` body with an exit-0 status is contradictory and a script
            # checking $? would think the delete happened. (A declined interactive confirm
            # above is a user choice, not a failure, so it stays exit-0 per the CLI convention.)
            ch.raw_print(json.dumps({"success": False, "error": "Use --force in JSON mode"}))
            raise typer.Exit(1)

    # Execute delete
    result = remote_ops.execute_command(delete_cmd, server_config)

    if result.returncode == 0:
        msg = f"Deleted: {remote}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "path": remote}))
        else:
            ch.success(f"✓ {msg}")
        return True
    else:
        msg = result.stderr
        if options.get("json"):
            ch.raw_print(json.dumps({"success": False, "error": msg}))
        else:
            ch.error(f"Delete failed: {msg}")
        raise typer.Exit(1)


def mkdir_cmd(remote: str, options: dict[str, Any]):
    """Create remote directory.

    Args:
        remote: Remote path to create
        options: Command options (app, parents, mode, dry_run, json)
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_server  # noqa: PLC0415

    server_name = require_active_server(options, config_manager)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # A --dry-run preview mutates nothing, so it must not hold the host lock either.
    if not options.get("dry_run"):
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(config_manager, server_name, f"navig file mkdir: {remote}")

    server_config = config_manager.load_server_config(server_name)

    # SECURITY: Validate and quote mode
    mode = options.get("mode", "755")
    if not mode.isdigit() or len(mode) not in [3, 4]:
        ch.error("Invalid mode. Use numeric format like '755' or '0644'")
        raise typer.Exit(1)
    mode_quoted = shlex.quote(mode)

    # SECURITY: Quote remote path
    remote_quoted = shlex.quote(remote)

    # Build mkdir command
    mkdir_flags = []
    if options.get("parents"):
        mkdir_flags.append("-p")

    mkdir_cmd = f"mkdir {' '.join(mkdir_flags)} -m {mode_quoted} {remote_quoted}"

    # Dry run mode
    if options.get("dry_run"):
        msg = f"Would create: {remote} (mode: {mode})"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "dry_run": True, "action": mkdir_cmd}))
        else:
            ch.info(f"[DRY RUN] {msg}")
        return True

    # Execute mkdir
    result = remote_ops.execute_command(mkdir_cmd, server_config)

    if result.returncode == 0:
        msg = f"Created directory: {remote}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "path": remote, "mode": mode}))
        else:
            ch.success(f"✓ {msg}")
        return True
    else:
        msg = result.stderr
        if options.get("json"):
            ch.raw_print(json.dumps({"success": False, "error": msg}))
        else:
            ch.error(f"mkdir failed: {msg}")
        raise typer.Exit(1)


def chmod_cmd(remote: str, mode: str, options: dict[str, Any]):
    """Change file/directory permissions.

    Args:
        remote: Remote path
        mode: Permission mode (e.g., '755', '644')
        options: Command options (app, recursive, dry_run, json)
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_server  # noqa: PLC0415

    server_name = require_active_server(options, config_manager)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # A --dry-run preview mutates nothing, so it must not hold the host lock either.
    if not options.get("dry_run"):
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(config_manager, server_name, f"navig file edit --mode: {remote}")

    server_config = config_manager.load_server_config(server_name)

    # SECURITY: Validate mode format
    if not mode.isdigit() or len(mode) not in [3, 4]:
        msg = "Invalid mode. Use numeric format like '755' or '0644'"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": False, "error": msg}))
        else:
            ch.error(msg)
        raise typer.Exit(1)

    # SECURITY: Quote all parameters
    mode_quoted = shlex.quote(mode)
    remote_quoted = shlex.quote(remote)

    # Build chmod command
    chmod_flags = []
    if options.get("recursive"):
        chmod_flags.append("-R")

    chmod_cmd = f"chmod {' '.join(chmod_flags)} {mode_quoted} {remote_quoted}"

    # Dry run mode
    if options.get("dry_run"):
        msg = f"Would set permissions: {remote} -> {mode}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "dry_run": True, "action": chmod_cmd}))
        else:
            ch.info(f"[DRY RUN] {msg}")
        return True

    # Execute chmod
    result = remote_ops.execute_command(chmod_cmd, server_config)

    if result.returncode == 0:
        msg = f"Permissions set: {remote} -> {mode}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "path": remote, "mode": mode}))
        else:
            ch.success(f"✓ {msg}")
        return True
    else:
        msg = result.stderr
        if options.get("json"):
            ch.raw_print(json.dumps({"success": False, "error": msg}))
        else:
            ch.error(f"chmod failed: {msg}")
        raise typer.Exit(1)


def chown_cmd(remote: str, owner: str, options: dict[str, Any]):
    """Change file/directory ownership.

    Args:
        remote: Remote path
        owner: New owner (user or user:group)
        options: Command options (app, recursive, dry_run, json)
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_server  # noqa: PLC0415

    server_name = require_active_server(options, config_manager)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    # A --dry-run preview mutates nothing, so it must not hold the host lock either.
    if not options.get("dry_run"):
        from navig.core import host_lock  # noqa: PLC0415

        host_lock.guard_remote(config_manager, server_name, f"navig file edit --owner: {remote}")

    server_config = config_manager.load_server_config(server_name)

    # SECURITY: Quote all parameters to prevent command injection
    owner_quoted = shlex.quote(owner)
    remote_quoted = shlex.quote(remote)

    # Build chown command
    chown_flags = []
    if options.get("recursive"):
        chown_flags.append("-R")

    chown_cmd = f"chown {' '.join(chown_flags)} {owner_quoted} {remote_quoted}"

    # Dry run mode
    if options.get("dry_run"):
        msg = f"Would change owner: {remote} -> {owner}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "dry_run": True, "action": chown_cmd}))
        else:
            ch.info(f"[DRY RUN] {msg}")
        return True

    # Execute chown
    result = remote_ops.execute_command(chown_cmd, server_config)

    if result.returncode == 0:
        msg = f"Owner changed: {remote} -> {owner}"
        if options.get("json"):
            ch.raw_print(json.dumps({"success": True, "path": remote, "owner": owner}))
        else:
            ch.success(f"✓ {msg}")
        return True
    else:
        msg = result.stderr
        if options.get("json"):
            ch.raw_print(json.dumps({"success": False, "error": msg}))
        else:
            ch.error(f"chown failed: {msg}")
        raise typer.Exit(1)


def cat_file_cmd(
    remote: str,
    options: dict[str, Any],
    lines: str | None = None,
    head: bool = False,
    tail: bool = False,
):
    """Read and display remote file contents.

    This is a convenience command that replaces:
        navig run "cat /path/to/file"

    Args:
        remote: Remote file path
        options: Command options
        lines: Number of lines to show (for head/tail) or range (e.g., "100-200")
        head: Show first N lines
        tail: Show last N lines
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_host  # noqa: PLC0415

    host_name = require_active_host(options, config_manager)

    host_config = config_manager.load_host_config(host_name)

    # SECURITY: Quote remote path
    remote_quoted = shlex.quote(remote)

    # Parse lines parameter - could be single number or range
    start_line = None
    end_line = None
    line_count = None
    if lines:
        # Check if it's a range (e.g., "100-200" or "100:200")
        if "-" in lines and not lines.startswith("-"):
            parts = lines.split("-", 1)
            try:
                start_line = int(parts[0])
                end_line = int(parts[1])
            except ValueError:
                ch.error(f"Invalid line range: {lines}", "Use format: 100-200")
                raise typer.Exit(1)
        elif ":" in lines:
            parts = lines.split(":", 1)
            try:
                start_line = int(parts[0])
                end_line = int(parts[1])
            except ValueError:
                ch.error(f"Invalid line range: {lines}", "Use format: 100:200")
                raise typer.Exit(1)
        else:
            # Single number
            try:
                line_count = int(lines)
            except ValueError:
                ch.error(
                    f"Invalid line number: {lines}",
                    "Use an integer or range (e.g., 100-200)",
                )
                raise typer.Exit(1)

    # Build command based on options
    if start_line and end_line:
        # Range specified - use sed
        cmd = f"sed -n '{start_line},{end_line}p' {remote_quoted}"
    elif head and line_count:
        cmd = f"head -n {line_count} {remote_quoted}"
    elif tail and line_count:
        cmd = f"tail -n {line_count} {remote_quoted}"
    elif line_count:
        cmd = f"head -n {line_count} {remote_quoted}"
    else:
        cmd = f"cat {remote_quoted}"

    # Check if file exists first
    check_cmd = f"test -f {remote_quoted} && echo 'exists' || echo 'not_found'"
    result = remote_ops.execute_command(check_cmd, host_config)

    if "not_found" in result.stdout:
        if options.get("json"):
            ch.raw_print(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "command": "file.show",
                        "success": False,
                        "path": remote,
                        "error": "file_not_found",
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            ch.error(f"File not found: {remote}")
        raise typer.Exit(2)

    if options.get("json"):
        # JSON mode captures output instead of streaming.
        out = remote_ops.execute_command(cmd, host_config, capture_output=True)
        ch.raw_print(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "command": "file.show",
                    "success": out.returncode == 0,
                    "path": remote,
                    "stdout": out.stdout,
                    "stderr": out.stderr,
                    "returncode": out.returncode,
                    "lines": lines,
                    "head": bool(head),
                    "tail": bool(tail),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    if not options.get("quiet") and not options.get("raw"):
        ch.info(f"Contents of {remote}:")
        ch.console.print()

    # Execute and display
    remote_ops.execute_command(cmd, host_config, capture_output=False)


def write_file_cmd(
    remote: str,
    content: str | None,
    options: dict[str, Any],
    stdin: bool = False,
    local_file: Path | None = None,
    append: bool = False,
    mode: str | None = None,
    owner: str | None = None,
):
    """Write content to a remote file.

    This is a convenience command that replaces complex heredoc patterns like:
        navig run "cat > /path/file << 'EOF' ... EOF"

    Instead, you can use:
        navig write-file /path/file --content "file contents"
        navig write-file /path/file --stdin  (pipe content)
        navig write-file /path/file --from-file local.txt

    Args:
        remote: Remote file path to write
        content: Content to write (string)
        options: Command options
        stdin: Read content from stdin
        local_file: Read content from local file
        append: Append to file instead of overwrite
        mode: Set file permissions after writing
        owner: Set file owner after writing
    """
    import os
    import sys
    import tempfile

    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_host  # noqa: PLC0415

    host_name = require_active_host(options, config_manager)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    from navig.core import host_lock  # noqa: PLC0415

    host_lock.guard_remote(config_manager, host_name, f"navig file edit: {remote}")

    host_config = config_manager.load_host_config(host_name)

    # Resolve content from the appropriate source
    final_content = None

    if stdin:
        # Read from stdin
        if sys.stdin.isatty():
            ch.error(
                "No input provided via stdin.",
                "Pipe content to this command or use --content.",
            )
            raise typer.Exit(1)
        final_content = sys.stdin.read()
    elif local_file:
        # Read from local file
        if not local_file.exists():
            ch.error(f"Local file not found: {local_file}")
            raise typer.Exit(2)
        final_content = local_file.read_text(encoding="utf-8")
    elif content:
        final_content = content
    else:
        ch.error("No content provided.", "Use --content, --stdin, or --from-file.")
        raise typer.Exit(1)

    if not final_content:
        ch.error("Content is empty.")
        raise typer.Exit(1)

    # Confirm write operation
    if not ch.confirm_operation(
        operation_name=f"Write to: {remote}",
        operation_type="standard",
        host=host_name,
        details=f"{'Append' if append else 'Overwrite'} with {len(final_content)} bytes",
        auto_confirm=options.get("yes", False),
        force_confirm=options.get("confirm", False),
    ):
        ch.warning("Cancelled.")
        return False

    # Strategy: Write content to a temp file locally, upload via SCP, then move to final destination
    # This is more reliable than trying to escape content for shell commands

    try:
        # Create temp file with content
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".tmp", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(final_content)
            temp_path = Path(tf.name)

        # Determine temp remote path
        remote_temp = f"/tmp/.navig_write_{os.getpid()}.tmp"

        if not options.get("quiet"):
            ch.info(f"Writing to {remote}...")

        # Upload to temp location
        success = remote_ops.upload_file(temp_path, remote_temp, host_config)

        if not success:
            ch.error("Failed to upload content to server.")
            raise typer.Exit(1)

        # Move to final destination (or append)
        remote_quoted = shlex.quote(remote)

        if append:
            move_cmd = f"cat {shlex.quote(remote_temp)} >> {remote_quoted} && rm -f {shlex.quote(remote_temp)}"
        else:
            move_cmd = f"mv -f {shlex.quote(remote_temp)} {remote_quoted}"

        result = remote_ops.execute_command(move_cmd, host_config)

        if result.returncode != 0:
            ch.error(f"Failed to write file: {result.stderr}")
            raise typer.Exit(1)

        # Set permissions if specified
        if mode:
            chmod_result = remote_ops.execute_command(
                f"chmod {shlex.quote(mode)} {remote_quoted}", host_config
            )
            if chmod_result.returncode != 0:
                ch.warning(f"Failed to set permissions: {chmod_result.stderr}")

        # Set owner if specified
        if owner:
            chown_result = remote_ops.execute_command(
                f"chown {shlex.quote(owner)} {remote_quoted}", host_config
            )
            if chown_result.returncode != 0:
                ch.warning(f"Failed to set owner: {chown_result.stderr}")

        ch.success(f"✓ Written {len(final_content)} bytes to {remote}")
        return True

    finally:
        # Clean up local temp file
        if temp_path.exists():
            temp_path.unlink()


def _is_local_windows_host(config_manager: Any, host_name: str) -> bool:
    """This machine is the host AND it is Windows: no ``ls``/``find``/``tree -L`` there.

    Measured on a clean Windows 11 VM: the README's local-mode ``navig file list ~`` and
    ``--tree`` ran POSIX pipelines through cmd ("'ls' is not recognized", "FIND:
    Parameter format not correct", "'head' is not recognized") and exited 0. Linux and
    macOS local hosts have those tools, so their output is left exactly as it was.
    """
    import sys

    if sys.platform != "win32":
        return False
    try:
        return bool(config_manager.is_local_host(host_name))
    except Exception:  # noqa: BLE001 — unknown means remote, the previous behaviour
        return False


def _exit_with(result: Any) -> None:
    """Propagate a remote listing's failure — it used to exit 0 whatever happened."""
    code = getattr(result, "returncode", 0) or 0
    if code != 0:
        raise typer.Exit(code if 0 < code < 256 else 1)


def _local_dir_or_exit(remote: str) -> Path:
    from navig.platform.paths import resolve_user_path

    path = resolve_user_path(remote)
    if not path.is_dir():
        ch.error(f"Not a directory: {path}")
        raise typer.Exit(1)
    return path


def _local_entries(path: Path, show_all: bool) -> list[dict[str, Any]]:
    from datetime import datetime

    entries: list[dict[str, Any]] = []
    for child in sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        if not show_all and child.name.startswith("."):
            continue
        try:
            st = child.lstat()
        except OSError:
            continue
        # Windows' own "hidden" (the legacy `Application Data`/`Cookies` junctions in every
        # profile) counts like a dotfile: shown only with --all, as Explorer does.
        if not show_all and getattr(st, "st_file_attributes", 0) & 0x2:
            continue
        kind = "l" if child.is_symlink() else "d" if child.is_dir() else "f"
        entries.append(
            {
                "name": child.name,
                "type": kind,
                "size": st.st_size if kind == "f" else None,
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            }
        )
    return entries


def _print_local_listing(path: Path, entries: list[dict[str, Any]], human: bool) -> None:
    from navig.console_helper import Table

    def _size(n: int | None) -> str:
        if n is None:
            return ""
        if not human:
            return str(n)
        for unit in ("B", "K", "M", "G"):
            if n < 1024:
                return f"{n}{unit}"
            n //= 1024
        return f"{n}T"

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Name")
    table.add_column("Type", no_wrap=True)
    table.add_column("Size", no_wrap=True, justify="right")
    table.add_column("Modified", no_wrap=True)
    for e in entries:
        name = f"[bold]{e['name']}[/bold]" if e["type"] == "d" else e["name"]
        kind = {"d": "dir", "f": "file", "l": "link"}.get(e["type"], "")
        table.add_row(name, kind, _size(e["size"]), e["mtime"].replace("T", " "))
    ch.console.print(table)


def list_dir_cmd(
    remote: str,
    options: dict[str, Any],
    all: bool = False,
    long: bool = True,
    human: bool = True,
):
    """List remote directory contents.

    This is a convenience command that replaces:
        navig run "ls -la /path"

    Args:
        remote: Remote directory path
        options: Command options
        all: Show hidden files (dotfiles)
        long: Long format with details
        human: Human-readable sizes
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_host  # noqa: PLC0415

    host_name = require_active_host(options, config_manager)

    if _is_local_windows_host(config_manager, host_name):
        path = _local_dir_or_exit(remote)
        entries = _local_entries(path, all)
        if options.get("json"):
            ch.raw_print(
                json.dumps(
                    {
                        "schema_version": "1.0.0",
                        "command": "file.list",
                        "success": True,
                        "path": str(path),
                        "entries": entries,
                        "count": len(entries),
                        "stderr": "",
                        "returncode": 0,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return
        if not options.get("quiet") and not options.get("raw"):
            ch.info(f"Contents of {path}:")
            ch.console.print()
        _print_local_listing(path, entries, human)
        return

    host_config = config_manager.load_host_config(host_name)

    # SECURITY: Quote remote path
    remote_quoted = shlex.quote(remote)

    # Build ls command
    flags = []
    if long:
        flags.append("l")
    if all:
        flags.append("a")
    if human:
        flags.append("h")

    if flags:
        cmd = f"ls -{''.join(flags)} {remote_quoted}"
    else:
        cmd = f"ls {remote_quoted}"

    if options.get("json"):
        # Prefer a structured listing from find. Fallback to ls -1.
        # %y: file type (f,d,l,...) %s: size bytes %TY-%Tm-%Td %TH:%TM:%TS: mtime
        find_cmd = (
            f"find {remote_quoted} -maxdepth 1 -mindepth 1 "
            f"-printf '%f|%y|%s|%TY-%Tm-%TdT%TH:%TM:%TS\\n' 2>/dev/null"
        )
        out = remote_ops.execute_command(find_cmd, host_config, capture_output=True)

        entries = []
        if out.returncode == 0 and out.stdout:
            for line in out.stdout.splitlines():
                parts = line.split("|", 3)
                if len(parts) != 4:
                    continue
                name, ftype, size, mtime = parts
                entries.append(
                    {
                        "name": name,
                        "type": ftype,
                        "size": int(size) if str(size).isdigit() else None,
                        "mtime": mtime,
                    }
                )
        else:
            # Fallback: best-effort names.
            ls_flags = "-1A" if all else "-1"
            ls_out = remote_ops.execute_command(
                f"ls {ls_flags} {remote_quoted}", host_config, capture_output=True
            )
            if ls_out.stdout:
                for name in ls_out.stdout.splitlines():
                    if name.strip():
                        entries.append(
                            {
                                "name": name.strip(),
                                "type": None,
                                "size": None,
                                "mtime": None,
                            }
                        )
            out = ls_out

        ch.raw_print(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "command": "file.list",
                    "success": out.returncode == 0,
                    "path": remote,
                    "entries": entries,
                    "count": len(entries),
                    "stderr": out.stderr,
                    "returncode": out.returncode,
                },
                indent=2,
                sort_keys=True,
            )
        )
        return

    if not options.get("quiet") and not options.get("raw"):
        ch.info(f"Contents of {remote}:")
        ch.console.print()

    _exit_with(remote_ops.execute_command(cmd, host_config, capture_output=False))


def tree_cmd(remote: str, options: dict[str, Any], depth: int = 2, dirs_only: bool = False):
    """Show directory tree structure.

    Args:
        remote: Remote directory path
        options: Command options
        depth: Maximum depth to display
        dirs_only: Show only directories
    """
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    remote_ops = RemoteOperations(config_manager)

    from navig.cli.recovery import require_active_host  # noqa: PLC0415

    host_name = require_active_host(options, config_manager)

    if _is_local_windows_host(config_manager, host_name):
        from rich.tree import Tree

        root = _local_dir_or_exit(remote)
        shown = {"n": 0}
        limit = 100  # the same cap the remote `find … | head -100` fallback applies

        def _walk(node: Tree, path: Path, level: int) -> None:
            if level > depth:
                return
            try:
                children = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                if shown["n"] >= limit:
                    return
                is_dir = child.is_dir() and not child.is_symlink()
                if dirs_only and not is_dir:
                    continue
                shown["n"] += 1
                branch = node.add(f"[bold]{child.name}[/bold]" if is_dir else child.name)
                if is_dir:
                    _walk(branch, child, level + 1)

        tree = Tree(f"[bold]{root}[/bold]")
        _walk(tree, root, 1)
        if not options.get("quiet") and not options.get("raw"):
            ch.info(f"Tree view of {root}:")
            ch.console.print()
        ch.console.print(tree)
        if shown["n"] >= limit:
            ch.dim(f"(first {limit} entries)")
        return

    host_config = config_manager.load_host_config(host_name)

    # SECURITY: Quote remote path
    remote_quoted = shlex.quote(remote)

    # Build tree command (fallback to find if tree not installed)
    cmd_parts = ["tree"]
    cmd_parts.append(f"-L {depth}")
    if dirs_only:
        cmd_parts.append("-d")
    cmd_parts.append(remote_quoted)

    tree_cmd = " ".join(cmd_parts)

    # Fallback using find if tree is not installed
    fallback_cmd = f"find {remote_quoted} -maxdepth {depth} -print | sort | head -100"

    full_cmd = f"command -v tree >/dev/null 2>&1 && {tree_cmd} || ({fallback_cmd})"

    if not options.get("quiet") and not options.get("raw"):
        ch.info(f"Tree view of {remote}:")
        ch.console.print()

    _exit_with(remote_ops.execute_command(full_cmd, host_config, capture_output=False))
