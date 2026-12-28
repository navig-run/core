"""Backup Commands - Comprehensive backup and restore system"""

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from rich.table import Table

from navig import console_helper as ch
from navig.commands._db_utils import calculate_file_checksum, create_mysql_config_file
from navig.core.connection import REMOTE_STEP_TIMEOUT_S
from navig.core.proc_text import decode_console_result


def _read_backup_metadata(metadata_file: Path) -> dict[str, Any] | None:
    """Read a backup's ``metadata.json``, tolerating a corrupt/unreadable file.

    Metadata is written atomically, but a file can still be damaged out-of-band (disk
    error, a manual edit, a partially-copied backup dir, or a legacy pre-atomic backup).
    An unguarded ``json.load`` there would raise and crash ``navig backup list`` — hiding
    EVERY backup exactly when the operator most needs to see them, and blocking a restore
    that could otherwise still proceed (the metadata is only descriptive). Return ``None``
    so callers degrade to the same "no metadata" path they already have.
    """
    try:
        with open(metadata_file, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):  # ValueError covers JSONDecodeError AND UnicodeDecodeError
        return None
    return data if isinstance(data, dict) else None


def _run_scp_command(
    ssh_key: str,
    user: str,
    host: str,
    remote_path: str,
    local_path: Path,
    capture_output: bool = True,
) -> subprocess.CompletedProcess:
    """
    Run SCP command securely without shell=True.

    Args:
        ssh_key: Path to SSH private key
        user: SSH username
        host: Remote host address
        remote_path: Path on remote server
        local_path: Local destination path
        capture_output: Whether to capture stdout/stderr

    Returns:
        CompletedProcess result
    """
    cmd = ["scp", "-i", str(ssh_key), f"{user}@{host}:{remote_path}", str(local_path)]
    return subprocess.run(cmd, check=True, capture_output=capture_output)


def _verify_disk_space(
    backup_dir: Path, estimated_size_mb: float = 100.0, safety_margin: float = 1.5
) -> tuple[bool, str]:
    """
    Verify sufficient disk space before backup.

    Args:
        backup_dir: Directory where backup will be stored
        estimated_size_mb: Estimated backup size in MB
        safety_margin: Multiplier for safety (1.5 = require 150% of estimated size)

    Returns:
        (success: bool, message: str)
    """
    try:
        stat = shutil.disk_usage(backup_dir.parent if not backup_dir.exists() else backup_dir)
        free_mb = stat.free / (1024 * 1024)
        required_mb = estimated_size_mb * safety_margin

        if free_mb < required_mb:
            return (
                False,
                f"Insufficient disk space: {free_mb:.0f} MB free, {required_mb:.0f} MB required",
            )

        return True, f"Disk space OK: {free_mb:.0f} MB free"
    except OSError as e:
        return False, f"Failed to check disk space: {e}"

def _result_stdout_text(result: subprocess.CompletedProcess | object) -> str:
    """Return normalized stdout text from command results."""
    return str(getattr(result, "stdout", "") or "")


def _result_indicates_missing(result: subprocess.CompletedProcess | object) -> bool:
    """Return True when a probe command returned the sentinel 'missing'."""
    return _result_stdout_text(result).strip() == "missing"


def backup_system_config(name: str | None, options: dict[str, Any]):
    """Backup system configuration files."""
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    from navig.cli.recovery import require_active_server  # noqa: PLC0415
    server_name = require_active_server(options, config_manager)

    # No host lock: this backup only runs `test`/`find` on the host and downloads over
    # SCP — a read. Claiming the host would block it behind another session's work and
    # leave a lock that blocks later mutations (only `backup hestia` writes remotely).

    server_config = config_manager.load_server_config(server_name)
    remote_ops = RemoteOperations(config_manager)

    # Generate backup name
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_name = name or f"{server_name}_config_{timestamp}"
    backup_dir = config_manager.backups_dir / backup_name / "configs"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if options.get("dry_run"):
        ch.info(f"[DRY RUN] Would create backup: {backup_dir}")
        ch.info("[DRY RUN] Would backup system configuration files")
        return

    ch.info(f"📦 Creating system configuration backup: {backup_name}")

    # Configuration files to backup
    config_files = [
        "/etc/ssh/sshd_config",
        "/etc/ufw/ufw.conf",
        "/etc/fail2ban/jail.local",
        "/etc/hosts",
        "/etc/hostname",
        "/etc/timezone",
        "/etc/fstab",
        "/etc/crontab",
    ]

    results = []
    success_count = 0

    for remote_file in config_files:
        # Check if file exists
        check_cmd = f'test -f {remote_file} && echo "exists" || echo "missing"'
        result = remote_ops.execute_command(check_cmd, server_config)

        if _result_indicates_missing(result):
            ch.warning(f"⊘ {remote_file} (not found)")
            results.append({"file": remote_file, "status": "skipped", "reason": "not found"})
            continue

        # Download file
        local_file = backup_dir / remote_file.replace("/", "_")

        try:
            _run_scp_command(
                server_config["ssh_key"],
                server_config["user"],
                server_config["host"],
                remote_file,
                local_file,
            )
            ch.success(f"{remote_file}")
            results.append({"file": remote_file, "status": "success"})
            success_count += 1
        except subprocess.CalledProcessError:
            ch.warning(f"✗ {remote_file} (access denied)")
            results.append({"file": remote_file, "status": "failed", "reason": "access denied"})

    # Save metadata
    metadata = {
        "timestamp": timestamp,
        "server": server_name,
        "type": "system-config",
        "files": results,
        "success_count": success_count,
        "total_files": len(config_files),
    }

    metadata_file = backup_dir.parent / "metadata.json"
    metadata_file.parent.mkdir(parents=True, exist_ok=True)
    _tmp_m1: Path | None = None
    try:
        _fd_m1, _tmp_m1s = tempfile.mkstemp(dir=metadata_file.parent, suffix=".tmp")
        _tmp_m1 = Path(_tmp_m1s)
        with os.fdopen(_fd_m1, "w", encoding="utf-8") as _fh_m1:
            json.dump(metadata, _fh_m1, indent=2)
        os.replace(_tmp_m1, metadata_file)
        _tmp_m1 = None
    finally:
        if _tmp_m1 is not None:
            _tmp_m1.unlink(missing_ok=True)

    # Exit honesty: if every file we tried FAILED (0 saved), this is a failure, not
    # "complete" — a skipped/not-found file is not a failure. backup_all collects the
    # raised typer.Exit so `--all` stays truthful.
    all_failed = (
        len([r for r in results if r.get("status") == "failed"]) > 0
        and success_count == 0
    )

    if options.get("json"):
        ch.raw_print(json.dumps(metadata))
    elif all_failed:
        ch.error("❌ System configuration backup FAILED — every file failed (0 saved)")
        ch.info(f"   Location: {backup_dir.parent}")
    else:
        ch.success("✅ System configuration backup complete")
        ch.info(f"   Location: {backup_dir.parent}")
        ch.info(f"   Files backed up: {success_count}/{len(config_files)}")

    if all_failed:
        raise typer.Exit(1)


def backup_all_databases(name: str | None, compress: str, options: dict[str, Any]):
    """Backup all databases with compression."""
    from navig.config import get_config_manager
    from navig.tunnel import TunnelManager

    config_manager = get_config_manager()
    tunnel_manager = TunnelManager(config_manager)

    from navig.cli.recovery import require_active_server  # noqa: PLC0415
    server_name = require_active_server(options, config_manager)

    server_config = config_manager.load_server_config(server_name)

    # Generate backup name
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_name = name or f"{server_name}_databases_{timestamp}"
    backup_dir = config_manager.backups_dir / backup_name / "databases"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if options.get("dry_run"):
        ch.info(f"[DRY RUN] Would create database backup: {backup_dir}")
        ch.info(f"[DRY RUN] Compression: {compress}")
        return

    ch.info(f"🗄️  Creating database backup: {backup_name}")
    ch.info(f"   Compression: {compress}")

    # Verify disk space (estimate 100MB per database)
    space_ok, space_msg = _verify_disk_space(backup_dir, estimated_size_mb=100.0)
    if not space_ok:
        ch.error(space_msg)
        ch.error("Backup cancelled - free up disk space and try again")
        ch.info("")
        ch.info("Free up space:")
        ch.info("  1. Remove old backups: navig list-backups (delete oldest)")
        ch.info("  2. Clean system logs: navig cleanup-logs")
        ch.info("  3. Check disk usage: df -h")
        ch.info("  4. Remove temp files: rm -rf /tmp/*")
        ch.info("  5. Compress backups: Use --compress gzip flag")
        raise typer.Exit(1)

    if options.get("verbose"):
        ch.dim(f"   {space_msg}")

    # Ensure tunnel
    tunnel_info = tunnel_manager.get_tunnel_status(server_name)
    if not tunnel_info:
        ch.info("   Starting tunnel...")
        tunnel_info = tunnel_manager.start_tunnel(server_name)

    db_config = server_config["database"]

    # Create secure config file (prevents password in process listings)
    config_file = create_mysql_config_file(db_config["user"], db_config["password"])

    try:
        # Get list of databases
        list_cmd = [
            "mysql",
            f"--defaults-file={config_file}",
            "-h",
            "127.0.0.1",
            "-P",
            str(tunnel_info["local_port"]),
            "-e",
            "SHOW DATABASES;",
        ]

        try:
            result = decode_console_result(subprocess.run(list_cmd, capture_output=True, check=True))
            databases = [
                db.strip()
                for db in result.stdout.split("\n")
                if db.strip()
                and db.strip() != "Database"
                and db.strip() not in ["information_schema", "performance_schema", "mysql", "sys"]
            ]
        except FileNotFoundError:
            ch.error("mysql client not found. Please install MySQL client tools.")
            raise typer.Exit(1)
        except subprocess.CalledProcessError as e:
            ch.error(f"Failed to list databases: {e.stderr}")
            raise typer.Exit(1)

        if not databases:
            ch.warning("No databases found")
            return

        results = []
        total_size = 0

        for db_name in databases:
            ch.info(f"   Backing up: {db_name}...")

            # Dump database
            dump_file = backup_dir / f"{db_name}.sql"
            dump_cmd = [
                "mysqldump",
                f"--defaults-file={config_file}",
                "-h",
                "127.0.0.1",
                "-P",
                str(tunnel_info["local_port"]),
                "--single-transaction",
                "--routines",
                "--triggers",
                db_name,
            ]

            try:
                with open(dump_file, "w", encoding="utf-8") as f:
                    subprocess.run(dump_cmd, stdout=f, stderr=subprocess.PIPE, check=True)

                # Compress if requested
                if compress in ["gzip", "zstd"]:
                    if compress == "gzip":
                        compress_cmd = ["gzip", str(dump_file)]
                        final_file = dump_file.with_suffix(".sql.gz")
                    else:  # zstd
                        compress_cmd = [
                            "zstd",
                            str(dump_file),
                            "-o",
                            str(dump_file.with_suffix(".sql.zst")),
                        ]
                        final_file = dump_file.with_suffix(".sql.zst")

                    try:
                        subprocess.run(compress_cmd, check=True, capture_output=True)
                        # Verify compressed file exists before deleting original
                        if final_file.exists() and final_file.stat().st_size > 0:
                            dump_file.unlink(missing_ok=True)  # Remove uncompressed file
                            file_size = final_file.stat().st_size / (1024 * 1024)
                        else:
                            ch.warning("   Compression verification failed, keeping uncompressed")
                            final_file = dump_file
                            file_size = dump_file.stat().st_size / (1024 * 1024)
                    except FileNotFoundError:
                        ch.warning(f"   {compress} not found, keeping uncompressed")
                        final_file = dump_file
                        file_size = dump_file.stat().st_size / (1024 * 1024)
                    except subprocess.CalledProcessError as e:
                        ch.warning(f"   Compression failed: {e}, keeping uncompressed")
                        final_file = dump_file
                        file_size = dump_file.stat().st_size / (1024 * 1024)
                else:
                    final_file = dump_file
                    file_size = dump_file.stat().st_size / (1024 * 1024)

                # Calculate checksum for integrity verification
                checksum = calculate_file_checksum(final_file)

                total_size += file_size
                ch.success(f"   ✓ {db_name} ({file_size:.2f} MB)")
                if options.get("verbose"):
                    ch.dim(f"     Checksum: {checksum[:16]}...")

                results.append(
                    {
                        "database": db_name,
                        "status": "success",
                        "size_mb": round(file_size, 2),
                        "checksum": checksum,
                        "file": final_file.name,
                    }
                )
            except subprocess.CalledProcessError as e:
                ch.error(f"   ✗ {db_name} (dump failed: {e})")
                results.append({"database": db_name, "status": "failed", "error": str(e)})
                # Continue with other databases even if one fails
    finally:
        # Always cleanup temp config file
        try:
            os.unlink(config_file)
        except OSError:
            pass  # best-effort cleanup

    # Save metadata
    metadata = {
        "timestamp": timestamp,
        "server": server_name,
        "type": "databases",
        "compression": compress,
        "databases": results,
        "total_size_mb": round(total_size, 2),
        "success_count": len([r for r in results if r["status"] == "success"]),
        "total_count": len(databases),
    }

    metadata_file = backup_dir.parent / "metadata.json"
    metadata_file.parent.mkdir(parents=True, exist_ok=True)
    _tmp_m2: Path | None = None
    try:
        _fd_m2, _tmp_m2s = tempfile.mkstemp(dir=metadata_file.parent, suffix=".tmp")
        _tmp_m2 = Path(_tmp_m2s)
        with os.fdopen(_fd_m2, "w", encoding="utf-8") as _fh_m2:
            json.dump(metadata, _fh_m2, indent=2)
        os.replace(_tmp_m2, metadata_file)
        _tmp_m2 = None
    finally:
        if _tmp_m2 is not None:
            _tmp_m2.unlink(missing_ok=True)

    # Exit honesty: a dump "succeeds" on the command's exit code, and every dump can
    # fail (wrong creds, mysqldump missing) while SHOW DATABASES succeeded. If we
    # attempted databases and NONE succeeded, this is a failure — don't print
    # "complete" / exit 0, or a nightly `navig backup` checking $LASTEXITCODE (and
    # backup_all, which already collects a raised typer.Exit) records a zero-data run
    # as success.
    all_failed = (
        len([r for r in results if r.get("status") == "failed"]) > 0
        and metadata["success_count"] == 0
    )

    if options.get("json"):
        ch.raw_print(json.dumps(metadata))
    elif all_failed:
        ch.error(f"❌ Database backup FAILED — every dump failed (0/{metadata['total_count']})")
        ch.info(f"   Location: {backup_dir.parent}")
    else:
        ch.success("✅ Database backup complete")
        ch.info(f"   Location: {backup_dir.parent}")
        ch.info(f"   Databases: {metadata['success_count']}/{metadata['total_count']}")
        ch.info(f"   Total size: {total_size:.2f} MB")

    if all_failed:
        raise typer.Exit(1)


def backup_hestia(name: str | None, options: dict[str, Any]):
    """Backup comprehensive HestiaCP configuration."""
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    from navig.cli.recovery import require_active_server  # noqa: PLC0415
    server_name = require_active_server(options, config_manager)

    # Multi-agent safety: claim the host before mutating it (navig.core.host_lock).
    from navig.core import host_lock  # noqa: PLC0415

    if not options.get("dry_run"):  # a dry run mutates nothing, so it claims no host
        host_lock.guard_remote(config_manager, server_name, "navig backup hestia")

    server_config = config_manager.load_server_config(server_name)
    remote_ops = RemoteOperations(config_manager)

    # Check if HestiaCP is installed
    check_cmd = 'command -v v-list-users >/dev/null 2>&1 && echo "installed" || echo "missing"'
    result = remote_ops.execute_command(check_cmd, server_config)

    if _result_indicates_missing(result):
        # An optional component that is simply not installed is a SKIP, not a
        # failure — `backup_all` (navig backup run --all) calls this in sequence,
        # and most servers do not run HestiaCP. Exiting non-zero here would abort
        # a comprehensive backup on every non-Hestia box. Absence → exit 0.
        #
        # Reported as a SKIP, not `ch.error`: the exit code already says "fine",
        # so a red ✗ over it contradicted the very decision above and made a
        # routine non-Hestia box look like a failed backup. Matches the sibling
        # skip in `backup_config` (⊘ … not found).
        ch.warning("⊘ HestiaCP not detected on this server — skipped")
        return

    # Generate backup name
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_name = name or f"{server_name}_hestia_{timestamp}"
    backup_dir = config_manager.backups_dir / backup_name / "hestia"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if options.get("dry_run"):
        ch.info(f"[DRY RUN] Would create HestiaCP backup: {backup_dir}")
        return

    ch.info(f"🎛️  Creating HestiaCP backup: {backup_name}")

    # Directories to backup
    hestia_dirs = [
        {
            "remote": "/usr/local/hestia/conf",
            "local": "conf",
            "desc": "Configuration files",
        },
        {
            "remote": "/usr/local/hestia/data/users",
            "local": "users",
            "desc": "User data",
        },
        {"remote": "/usr/local/hestia/ssl", "local": "ssl", "desc": "SSL certificates"},
        {
            "remote": "/usr/local/hestia/data/templates",
            "local": "templates",
            "desc": "Custom templates",
        },
        {
            "remote": "/usr/local/hestia/data/zones",
            "local": "zones",
            "desc": "DNS zone files",
        },
    ]

    results = []
    total_size = 0
    success_count = 0

    for dir_info in hestia_dirs:
        remote_path = dir_info["remote"]
        local_name = dir_info["local"]
        desc = dir_info["desc"]

        ch.info(f"   Backing up {desc}...")

        # Check if directory exists
        check_cmd = f'test -d {remote_path} && echo "exists" || echo "missing"'
        result = remote_ops.execute_command(check_cmd, server_config)

        if _result_indicates_missing(result):
            ch.warning(f"   ⊘ {remote_path} (not found)")
            results.append({"directory": remote_path, "desc": desc, "status": "skipped"})
            continue

        # Create tar archive on remote server
        tar_file = f"/tmp/hestia_{local_name}_{timestamp}.tar.gz"
        # The server's path, not this machine's: Path() turns it into backslashes on Windows.
        parent_dir = str(PurePosixPath(remote_path).parent)
        dir_name = PurePosixPath(remote_path).name

        # umask: the archive holds keys and account data, and /tmp is readable by everyone.
        tar_cmd = f"umask 077; cd '{parent_dir}' && tar --exclude='*.log' --exclude='*.log.*' -czf '{tar_file}' '{dir_name}'"
        # Download archive
        local_dir = backup_dir / local_name
        local_dir.mkdir(parents=True, exist_ok=True)
        local_tar = local_dir / f"{local_name}.tar.gz"

        try:
            result = remote_ops.execute_command(
                tar_cmd, server_config, timeout=REMOTE_STEP_TIMEOUT_S
            )
            # tar exits 1 when a file changed while it was read (the archive is still
            # complete) and 2 or more when it could not write a usable archive.
            if result.returncode > 1:
                raise RuntimeError((result.stderr or "tar failed on the server").strip())

            _run_scp_command(
                server_config["ssh_key"],
                server_config["user"],
                server_config["host"],
                tar_file,
                local_tar,
            )

            # Extract locally — guard against path traversal (zip-slip): the tar
            # is produced by / downloaded from a remote server, so a compromised
            # host could embed `../` members to write outside local_dir (R9).
            with tarfile.open(local_tar, "r:gz") as tar:
                _dest = local_dir.resolve()
                for _member in tar.getmembers():
                    _target = (_dest / _member.name).resolve()
                    if _target != _dest and _dest not in _target.parents:
                        raise ValueError(f"Unsafe archive entry: {_member.name}")
                tar.extractall(local_dir)

            # Remove tar file after extraction
            local_tar.unlink()

            # Get size
            size = sum(f.stat().st_size for f in local_dir.rglob("*") if f.is_file()) / (
                1024 * 1024
            )
            file_count = len(list(local_dir.rglob("*")))

            total_size += size
            success_count += 1

            ch.success(f"   ✓ {desc} - {file_count} files, {size:.2f} MB")
            results.append(
                {
                    "directory": remote_path,
                    "desc": desc,
                    "status": "success",
                    "files": file_count,
                    "size_mb": round(size, 2),
                }
            )

        except Exception as e:
            ch.error(f"   ✗ {desc} (failed: {str(e)})")
            results.append({"directory": remote_path, "desc": desc, "status": "failed"})
        finally:
            # Also after a failure, or a copy of the server's keys stays in /tmp.
            try:
                remote_ops.execute_command(f"rm -f {tar_file}", server_config)
            except Exception as e:  # noqa: BLE001 — the next directory must still be saved
                ch.warning(f"   Could not remove {tar_file} from the server: {e}")

    # Save metadata
    metadata = {
        "timestamp": timestamp,
        "server": server_name,
        "type": "hestia",
        "directories": results,
        "total_size_mb": round(total_size, 2),
        "success_count": success_count,
        "total_count": len(hestia_dirs),
    }

    metadata_file = backup_dir.parent / "metadata.json"
    metadata_file.parent.mkdir(parents=True, exist_ok=True)
    _tmp_m3: Path | None = None
    try:
        _fd_m3, _tmp_m3s = tempfile.mkstemp(dir=metadata_file.parent, suffix=".tmp")
        _tmp_m3 = Path(_tmp_m3s)
        with os.fdopen(_fd_m3, "w", encoding="utf-8") as _fh_m3:
            json.dump(metadata, _fh_m3, indent=2)
        os.replace(_tmp_m3, metadata_file)
        _tmp_m3 = None
    finally:
        if _tmp_m3 is not None:
            _tmp_m3.unlink(missing_ok=True)

    # Exit honesty, same rule as backup_system_config / backup_all_databases: if we
    # attempted directories and NONE was saved, "complete" is a lie. A skipped
    # (not-found) directory is not a failure — only a real download/extract error
    # counts, so a partial HestiaCP install still exits 0.
    all_failed = (
        len([r for r in results if r.get("status") == "failed"]) > 0 and success_count == 0
    )

    if options.get("json"):
        ch.raw_print(json.dumps(metadata))
    elif all_failed:
        ch.error(f"❌ HestiaCP backup FAILED — every directory failed (0/{len(hestia_dirs)})")
        ch.info(f"   Location: {backup_dir.parent}")
    else:
        ch.success("✅ HestiaCP backup complete")
        ch.info(f"   Location: {backup_dir.parent}")
        ch.info(f"   Directories: {success_count}/{len(hestia_dirs)}")
        ch.info(f"   Total size: {total_size:.2f} MB")
    if all_failed:
        raise typer.Exit(1)


def backup_web_config(name: str | None, options: dict[str, Any]):
    """Backup web server configurations."""
    from navig.config import get_config_manager
    from navig.remote import RemoteOperations

    config_manager = get_config_manager()
    from navig.cli.recovery import require_active_server  # noqa: PLC0415
    server_name = require_active_server(options, config_manager)

    # No host lock: this backup only runs `test`/`find` on the host and downloads over
    # SCP — a read. Claiming the host would block it behind another session's work and
    # leave a lock that blocks later mutations (only `backup hestia` writes remotely).

    server_config = config_manager.load_server_config(server_name)
    remote_ops = RemoteOperations(config_manager)

    # Generate backup name
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_name = name or f"{server_name}_webserver_{timestamp}"
    backup_dir = config_manager.backups_dir / backup_name / "webservers"
    backup_dir.mkdir(parents=True, exist_ok=True)

    if options.get("dry_run"):
        ch.info(f"[DRY RUN] Would create web server backup: {backup_dir}")
        return

    ch.info(f"🌐 Creating web server backup: {backup_name}")

    results = {"nginx": [], "apache": []}

    # Nginx configuration
    nginx_files = [
        "/etc/nginx/nginx.conf",
        "/etc/nginx/sites-available/",
        "/etc/nginx/sites-enabled/",
    ]

    nginx_dir = backup_dir / "nginx"
    nginx_dir.mkdir(exist_ok=True)

    for remote_path in nginx_files:
        is_dir = remote_path.endswith("/")
        check_cmd = f'test -{"d" if is_dir else "f"} {remote_path.rstrip("/")} && echo "exists" || echo "missing"'
        result = remote_ops.execute_command(check_cmd, server_config)

        if _result_indicates_missing(result):
            continue

        if is_dir:
            # Backup directory
            local_subdir = nginx_dir / Path(remote_path.rstrip("/")).name
            local_subdir.mkdir(exist_ok=True)

            # List files and download each
            files_cmd = f"find {remote_path.rstrip('/')} -type f"
            files_result = remote_ops.execute_command(files_cmd, server_config)

            for file_path in _result_stdout_text(files_result).strip().split("\n"):
                if file_path:
                    local_file = local_subdir / Path(file_path).name
                    try:
                        _run_scp_command(
                            server_config["ssh_key"],
                            server_config["user"],
                            server_config["host"],
                            file_path,
                            local_file,
                        )
                        results["nginx"].append({"file": file_path, "status": "success"})
                    except (OSError, subprocess.CalledProcessError) as exc:
                        ch.error(f"   ✗ Nginx: {file_path} ({exc})")
                        results["nginx"].append(
                            {"file": file_path, "status": "failed", "error": str(exc)})
        else:
            # Backup single file
            local_file = nginx_dir / Path(remote_path).name
            try:
                _run_scp_command(
                    server_config["ssh_key"],
                    server_config["user"],
                    server_config["host"],
                    remote_path,
                    local_file,
                )
                ch.success(f"   ✓ Nginx: {remote_path}")
                results["nginx"].append({"file": remote_path, "status": "success"})
            except (OSError, subprocess.CalledProcessError) as exc:
                ch.error(f"   ✗ Nginx: {remote_path} ({exc})")
                results["nginx"].append(
                    {"file": remote_path, "status": "failed", "error": str(exc)})

    # Apache configuration
    apache_files = [
        "/etc/apache2/apache2.conf",
        "/etc/apache2/ports.conf",
        "/etc/apache2/sites-available/",
        "/etc/apache2/sites-enabled/",
    ]

    apache_dir = backup_dir / "apache"
    apache_dir.mkdir(exist_ok=True)

    for remote_path in apache_files:
        is_dir = remote_path.endswith("/")
        check_cmd = f'test -{"d" if is_dir else "f"} {remote_path.rstrip("/")} && echo "exists" || echo "missing"'
        result = remote_ops.execute_command(check_cmd, server_config)

        if _result_indicates_missing(result):
            continue

        if is_dir:
            local_subdir = apache_dir / Path(remote_path.rstrip("/")).name
            local_subdir.mkdir(exist_ok=True)

            files_cmd = f"find {remote_path.rstrip('/')} -type f"
            files_result = remote_ops.execute_command(files_cmd, server_config)

            for file_path in _result_stdout_text(files_result).strip().split("\n"):
                if file_path:
                    local_file = local_subdir / Path(file_path).name
                    try:
                        _run_scp_command(
                            server_config["ssh_key"],
                            server_config["user"],
                            server_config["host"],
                            file_path,
                            local_file,
                        )
                        results["apache"].append({"file": file_path, "status": "success"})
                    except (OSError, subprocess.CalledProcessError) as exc:
                        ch.error(f"   ✗ Apache: {file_path} ({exc})")
                        results["apache"].append(
                            {"file": file_path, "status": "failed", "error": str(exc)})
        else:
            local_file = apache_dir / Path(remote_path).name
            try:
                _run_scp_command(
                    server_config["ssh_key"],
                    server_config["user"],
                    server_config["host"],
                    remote_path,
                    local_file,
                )
                ch.success(f"   ✓ Apache: {remote_path}")
                results["apache"].append({"file": remote_path, "status": "success"})
            except (OSError, subprocess.CalledProcessError) as exc:
                ch.error(f"   ✗ Apache: {remote_path} ({exc})")
                results["apache"].append(
                    {"file": remote_path, "status": "failed", "error": str(exc)})

    # Save metadata
    # Counted by STATUS, not by list length. The lists used to hold successes only —
    # because every failure was silently dropped — so `len()` happened to mean
    # "saved". Now that failures are recorded, `len()` would count them as backed-up
    # files: the same number lying in the opposite direction.
    saved = {k: [r for r in v if r.get("status") == "success"] for k, v in results.items()}
    failures = [r for v in results.values() for r in v if r.get("status") == "failed"]

    metadata = {
        "timestamp": timestamp,
        "server": server_name,
        "type": "webserver",
        "nginx_files": len(saved["nginx"]),
        "apache_files": len(saved["apache"]),
        "details": results,
    }

    metadata_file = backup_dir.parent / "metadata.json"
    metadata_file.parent.mkdir(parents=True, exist_ok=True)
    _tmp_m4: Path | None = None
    try:
        _fd_m4, _tmp_m4s = tempfile.mkstemp(dir=metadata_file.parent, suffix=".tmp")
        _tmp_m4 = Path(_tmp_m4s)
        with os.fdopen(_fd_m4, "w", encoding="utf-8") as _fh_m4:
            json.dump(metadata, _fh_m4, indent=2)
        os.replace(_tmp_m4, metadata_file)
        _tmp_m4 = None
    finally:
        if _tmp_m4 is not None:
            _tmp_m4.unlink(missing_ok=True)

    # Exit honesty, same rule as its sibling backup steps. A server with neither
    # nginx nor apache installed records no failures at all (every `test -f` said
    # missing), so it stays a clean exit 0 — only a real download error counts.
    all_failed = bool(failures) and not (saved["nginx"] or saved["apache"])

    if options.get("json"):
        ch.raw_print(json.dumps(metadata))
    elif all_failed:
        ch.error(f"❌ Web server backup FAILED — every file failed ({len(failures)} attempted, 0 saved)")
        ch.info(f"   Location: {backup_dir.parent}")
    else:
        ch.success("✅ Web server backup complete")
        ch.info(f"   Location: {backup_dir.parent}")
        ch.info(f"   Nginx files: {len(saved['nginx'])}")
        ch.info(f"   Apache files: {len(saved['apache'])}")
        if failures:
            ch.warning(f"   {len(failures)} file(s) failed to download")
    if all_failed:
        raise typer.Exit(1)


def backup_all(name: str | None, compress: str, options: dict[str, Any]):
    """Comprehensive backup of all server components."""
    from navig.config import get_config_manager

    config_manager = get_config_manager()
    from navig.cli.recovery import require_active_server  # noqa: PLC0415
    server_name = require_active_server(options, config_manager)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_name = name or f"{server_name}_full_{timestamp}"

    if options.get("dry_run"):
        ch.info(f"[DRY RUN] Would create comprehensive backup: {backup_name}")
        ch.info("[DRY RUN] Components: system config, databases, HestiaCP, web servers")
        return

    ch.info(f"📦 Creating comprehensive backup: {backup_name}")
    ch.info("")

    # Run all backup types — BEST-EFFORT. Each substep now raises typer.Exit on a
    # genuine failure (exit-honesty fix); calling them in a bare sequence would let
    # one failed component abort the whole comprehensive backup and skip the rest.
    # Instead, attempt every component, remember which genuinely failed, and exit
    # non-zero at the end only if at least one did — so `--all` stays truthful
    # (the ledger sees the real status) without a single failure hiding the others.
    failed: list[str] = []
    for label, step in (
        ("system config", lambda: backup_system_config(backup_name, options)),
        ("databases", lambda: backup_all_databases(backup_name, compress, options)),
        ("HestiaCP", lambda: backup_hestia(backup_name, options)),
        ("web config", lambda: backup_web_config(backup_name, options)),
    ):
        try:
            step()
        except typer.Exit as exc:
            code = exc.exit_code if isinstance(exc.exit_code, int) else 1
            if code != 0:
                failed.append(label)
        ch.info("")

    if failed:
        ch.error(
            f"Comprehensive backup incomplete: {', '.join(failed)} did not complete."
        )
        raise typer.Exit(1)

    ch.success(f"✅ Comprehensive backup complete: {backup_name}")
    ch.info(f"   Location: {config_manager.backups_dir / backup_name}")


def list_backups_cmd(options: dict[str, Any]):
    """List all available backups."""
    from navig.config import get_config_manager

    config_manager = get_config_manager()
    backups_dir = config_manager.backups_dir

    if not backups_dir.exists():
        ch.warning("No backups directory found")
        return

    backups = sorted(
        [d for d in backups_dir.iterdir() if d.is_dir()],
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )

    if not backups:
        ch.warning("No backups found")
        return

    if options.get("json"):
        backup_list = []
        for backup in backups:
            # unreadable/missing metadata → surface the backup as "unknown", never hide it
            metadata = _read_backup_metadata(backup / "metadata.json") or {"type": "unknown"}
            metadata["name"] = backup.name
            metadata["path"] = str(backup)
            backup_list.append(metadata)
        ch.raw_print(json.dumps({"backups": backup_list}))
    else:
        table = Table(title="📦 Available Backups", show_header=True, header_style="bold cyan")
        table.add_column("Name", style="cyan")
        table.add_column("Type", style="yellow")
        table.add_column("Date", style="green")
        table.add_column("Size", style="magenta", justify="right")

        for backup in backups:
            metadata = _read_backup_metadata(backup / "metadata.json")
            total_size = sum(f.stat().st_size for f in backup.rglob("*") if f.is_file()) / (
                1024 * 1024
            )
            if metadata is not None:
                backup_type = metadata.get("type", "unknown")
                timestamp = metadata.get("timestamp", "unknown")
                table.add_row(backup.name, backup_type, timestamp, f"{total_size:.2f} MB")
            else:
                # No or unreadable metadata — show basic info from the dir
                mtime = datetime.fromtimestamp(backup.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                table.add_row(backup.name, "unknown", mtime, f"{total_size:.2f} MB")

        ch.console.print(table)
        ch.info(f"\nBackups directory: {backups_dir}")


def _backup_components(backup_dir: Path) -> list[dict[str, Any]]:
    """Inventory a backup directory: one row per component, with file count and size."""
    rows: list[dict[str, Any]] = []
    for sub in sorted(p for p in backup_dir.iterdir() if p.is_dir()):
        files = [f for f in sub.rglob("*") if f.is_file()]
        rows.append({
            "component": sub.name,
            "files": len(files),
            "size_mb": round(sum(f.stat().st_size for f in files) / (1024 * 1024), 2),
            "path": str(sub),
        })
    return rows


def restore_backup_cmd(backup_name: str, component: str | None, options: dict[str, Any]):
    """Report what a backup contains. **Restore itself is not implemented.**

    This command used to print "⚠️ This will overwrite existing files/databases",
    take the operator's ``y``, and then do nothing and exit 0 — on the one path a
    person reaches while their server is already broken. Three separate lies in
    one command: a destructive warning about an action that never happens, consent
    collected for it, and a success exit code over a restore that did not occur.
    A script (or `navig backup restore x && …`) could not tell it apart from a
    real recovery.

    It is NOT quietly implemented here instead: writing over ``/etc/ssh/sshd_config``,
    importing across a live database, and untarring into ``/usr/local/hestia`` are
    remote-destructive operations that need an owner's decision and a tested
    rollback — an *untested* restore that really overwrites is far worse than one
    that does nothing. So the command now does the honest, useful half: it shows
    exactly what the backup holds and where, and exits non-zero so nothing
    downstream mistakes it for a completed restore.
    """
    from navig.config import get_config_manager

    config_manager = get_config_manager()
    backup_dir = config_manager.backups_dir / backup_name

    if not backup_dir.exists():
        ch.error(f"Backup not found: {backup_name}")
        raise typer.Exit(2)

    # A corrupt metadata.json must not stop us describing what is on disk.
    metadata = _read_backup_metadata(backup_dir / "metadata.json") or {"type": "unknown"}
    components = _backup_components(backup_dir)
    if component:
        components = [c for c in components if c["component"] == component]

    if options.get("dry_run"):
        # "[DRY RUN] Would restore from: …" was itself untrue — it would not.
        ch.warning("[DRY RUN] Restore is not implemented — nothing would be restored.")
        ch.info(f"[DRY RUN] Backup: {backup_name} ({metadata.get('type', 'unknown')})")
        return

    if options.get("json"):
        ch.raw_print(json.dumps({
            "restored": False,
            "reason": "restore is not implemented",
            "backup": backup_name,
            "type": metadata.get("type", "unknown"),
            "path": str(backup_dir),
            "components": components,
        }, indent=2))
        raise typer.Exit(1)

    ch.error(f"Restore is not implemented — nothing was restored from '{backup_name}'.")

    if component and not components:
        ch.warning(f"   (no component '{component}' in this backup)")

    if components:
        table = Table(
            title=f"📦 {backup_name} · {metadata.get('type', 'unknown')}",
            show_header=True,
            header_style="bold cyan",
        )
        table.add_column("Component", style="cyan", no_wrap=True)
        table.add_column("Files", justify="right", no_wrap=True)
        table.add_column("Size", justify="right", no_wrap=True)
        table.add_column("Path")  # the one wrappable column
        for c in components:
            table.add_row(c["component"], str(c["files"]), f"{c['size_mb']:.2f} MB", c["path"])
        ch.console.print(table)
    else:
        ch.warning(f"   This backup has no component directories: {backup_dir}")

    ch.info(f"  Restore these by hand from {backup_dir}")
    raise typer.Exit(1)


# ============================================================================
# TYPER SUB-APP — extracted from navig/cli/__init__.py
# ============================================================================

import typer  # noqa: E402

from navig.cli._callbacks import show_subcommand_help  # noqa: E402
from navig.deprecation import deprecation_warning  # noqa: E402

backup_app = typer.Typer(
    help="Backup and export NAVIG configuration",
    invoke_without_command=True,
    no_args_is_help=False,
)


@backup_app.callback()
def backup_callback(ctx: typer.Context):
    """Backup management - run without subcommand for help."""
    # Every subcommand in this module reads `ctx.obj["json"]` / `.get("yes")` etc.
    # The root `navig` callback populates it, but reaching a subcommand any other
    # way (a CliRunner test, `backup_app` mounted elsewhere) left it None, and
    # `ctx.obj.get(...)` on None raises AttributeError before the command runs.
    # The group callback runs before every subcommand, so guarding here covers all
    # 16 sites at once; child contexts inherit `obj` through the parent chain.
    ctx.ensure_object(dict)
    if ctx.invoked_subcommand is None:
        show_subcommand_help("backup", ctx)
        raise typer.Exit()


@backup_app.command("export")
def backup_export(
    ctx: typer.Context,
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Output file path (auto-generated if not provided)"
    ),
    format: str = typer.Option(
        "archive", "--format", "-f", help="Output format: 'archive' (tar.gz) or 'json'"
    ),
    include_secrets: bool = typer.Option(
        False,
        "--include-secrets",
        help="Include unredacted secrets (passwords, API keys)",
    ),
    encrypt: bool = typer.Option(
        False, "--encrypt", "-e", help="Encrypt the output with a password"
    ),
    password: str | None = typer.Option(
        None, "--password", "-p", help="Encryption password (prompted if not provided)"
    ),
    brain: bool = typer.Option(
        False,
        "--brain",
        help=(
            "Also carry this install's state — databases, memory, sessions, the cron "
            "jobs, the agent workspace, approvals, license and .env — to move the whole "
            "brain to another machine. Forces --include-secrets and REQUIRES --encrypt; "
            "the vault travels separately (navig vault backup)."
        ),
    ),
):
    """
    Export NAVIG configuration to a backup file.

    Creates a portable backup of all hosts, apps, and settings.
    By default, sensitive data (passwords, API keys) is redacted.

    Examples:
        navig backup export
        navig backup export --format json --output ~/my-backup.json
        navig backup export --include-secrets --encrypt
        navig backup export --brain --encrypt -o brain.tar.gz    # move this brain
    """
    from navig.commands.config_backup import export_config

    export_config(
        {
            "output": output,
            "format": format,
            "include_secrets": include_secrets,
            "encrypt": encrypt,
            "password": password,
            "scope": "brain" if brain else "config",
            "yes": ctx.obj.get("yes", False),
            "confirm": ctx.obj.get("confirm", False),
            "json": ctx.obj.get("json", False),
        }
    )


@backup_app.command("import")
def backup_import(
    ctx: typer.Context,
    file: Path = typer.Argument(..., help="Backup file to import"),
    merge: bool = typer.Option(
        True,
        "--merge/--replace",
        help=(
            "Merge (default): keep existing hosts/apps, add only new ones. "
            "--replace: OVERWRITE entries present in the backup. Neither mode "
            "deletes anything — entries absent from the backup are always kept."
        ),
    ),
    password: str | None = typer.Option(
        None, "--password", "-p", help="Decryption password (prompted if needed)"
    ),
    brain: bool = typer.Option(
        False,
        "--brain",
        help=(
            "Also restore this install's state (databases, memory, sessions, license) "
            "from a --brain export. Refuses while the daemon is running."
        ),
    ),
):
    """
    Import NAVIG configuration from a backup file.

    Restores hosts, apps, and settings from a previous export.

    Examples:
        navig backup import navig-config-20241206.tar.gz
        navig backup import backup.json --replace
        navig backup import encrypted-backup.tar.gz.enc --password mypassword
        navig backup import brain.tar.gz --brain --password mypassword
    """
    from navig.commands.config_backup import import_config

    import_config(
        {
            "file": file,
            "merge": merge,
            "password": password,
            "scope": "brain" if brain else "config",
            "yes": ctx.obj.get("yes", False),
            "confirm": ctx.obj.get("confirm", False),
            "json": ctx.obj.get("json", False),
        }
    )


@backup_app.command("show")
def backup_show(
    ctx: typer.Context,
    file: Path | None = typer.Argument(None, help="Backup file to inspect"),
    password: str | None = typer.Option(
        None, "--password", "-p", help="Decryption password if encrypted"
    ),
    plain: bool = typer.Option(False, "--plain", help="Output plain text for scripting"),
):
    """Show backup details or list all backups (canonical command)."""
    if file:
        from navig.commands.config_backup import inspect_export

        inspect_export(
            {
                "file": file,
                "password": password,
                "json": ctx.obj.get("json", False),
            }
        )
    else:
        from navig.commands.config_backup import list_exports

        list_exports(
            {
                "json": ctx.obj.get("json", False),
                "plain": plain,
            }
        )


@backup_app.command("run")
def backup_run(
    ctx: typer.Context,
    config: bool = typer.Option(False, "--config", help="Backup system configuration files"),
    db_all: bool = typer.Option(False, "--db-all", help="Backup all databases"),
    hestia: bool = typer.Option(False, "--hestia", help="Backup HestiaCP configuration"),
    web: bool = typer.Option(False, "--web", help="Backup web server configuration"),
    all: bool = typer.Option(False, "--all", help="Run comprehensive backup"),
    restore: str | None = typer.Option(
        None, "--restore", help="Restore from a comprehensive backup by name"
    ),
    component: str | None = typer.Option(None, "--component", help="Specific component to restore"),
    name: str | None = typer.Option(None, "--name", "-n", help="Custom backup name"),
    compress: str = typer.Option(
        "gzip",
        "--compress",
        "-c",
        help="Compression for database backups: none|gzip|zstd",
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Run server backup/restore operations (system config, DBs, Hestia, web)."""
    selected_count = sum(
        1 for flag in [config, db_all, hestia, web, all, restore is not None] if flag
    )

    if selected_count != 1:
        ch.error(
            "Choose exactly one backup operation.",
            "Use one of: --config, --db-all, --hestia, --web, --all, or --restore <name>.",
        )
        raise typer.Exit(1)

    if restore is not None:
        ctx.obj["force"] = force
        restore_backup_cmd(restore, component, ctx.obj)
        return

    if config:
        backup_system_config(name, ctx.obj)
    elif db_all:
        backup_all_databases(name, compress, ctx.obj)
    elif hestia:
        backup_hestia(name, ctx.obj)
    elif web:
        backup_web_config(name, ctx.obj)
    else:
        backup_all(name, compress, ctx.obj)


@backup_app.command("restore")
def backup_restore(
    ctx: typer.Context,
    backup_name: str = typer.Argument(..., help="Backup name to restore from"),
    component: str | None = typer.Option(
        None, "--component", "-c", help="Specific component to restore"
    ),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation"),
):
    """Report what a backup contains (restore itself is not implemented)."""
    ctx.obj["force"] = force
    restore_backup_cmd(backup_name, component, ctx.obj)


@backup_app.command("list", hidden=True)
def backup_list(
    ctx: typer.Context,
    plain: bool = typer.Option(
        False, "--plain", help="Output plain text (one backup per line) for scripting"
    ),
):
    """[DEPRECATED: Use 'navig backup show'] List available backups."""
    deprecation_warning("navig backup list", "navig backup show")
    from navig.commands.config_backup import list_exports

    list_exports(
        {
            "json": ctx.obj.get("json", False),
            "plain": plain,
        }
    )


@backup_app.command("inspect", hidden=True)
def backup_inspect(
    ctx: typer.Context,
    file: Path = typer.Argument(..., help="Backup file to inspect"),
    password: str | None = typer.Option(
        None, "--password", "-p", help="Decryption password if encrypted"
    ),
):
    """[DEPRECATED: Use 'navig backup show <file>'] Inspect backup contents."""
    deprecation_warning("navig backup inspect", "navig backup show <file>")
    from navig.commands.config_backup import inspect_export

    inspect_export(
        {
            "file": file,
            "password": password,
            "json": ctx.obj.get("json", False),
        }
    )


@backup_app.command("remove")
def backup_remove(
    ctx: typer.Context,
    file: Path = typer.Argument(..., help="Backup file to delete"),
):
    """Remove/delete a backup file (canonical command)."""
    from navig.commands.config_backup import delete_export

    delete_export(
        {
            "file": file,
            "yes": ctx.obj.get("yes", False),
            "confirm": ctx.obj.get("confirm", False),
            "json": ctx.obj.get("json", False),
        }
    )


@backup_app.command("delete", hidden=True)
def backup_delete(
    ctx: typer.Context,
    file: Path = typer.Argument(..., help="Backup file to delete"),
):
    """[DEPRECATED: Use 'navig backup remove'] Delete backup file."""
    deprecation_warning("navig backup delete", "navig backup remove")
    from navig.commands.config_backup import delete_export

    delete_export(
        {
            "file": file,
            "yes": ctx.obj.get("yes", False),
            "confirm": ctx.obj.get("confirm", False),
            "json": ctx.obj.get("json", False),
        }
    )


@backup_app.command("config")
def backup_config_cmd(
    ctx: typer.Context,
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Output file path (auto-generated if not provided)"
    ),
    format: str = typer.Option(
        "archive", "--format", "-f", help="Output format: 'archive' (tar.gz) or 'json'"
    ),
    include_secrets: bool = typer.Option(
        False,
        "--include-secrets",
        help="Include unredacted secrets (passwords, API keys)",
    ),
    encrypt: bool = typer.Option(
        False, "--encrypt", "-e", help="Encrypt the output with a password"
    ),
    password: str | None = typer.Option(
        None, "--password", "-p", help="Encryption password (prompted if not provided)"
    ),
):
    """
    Backup/export NAVIG configuration (hosts, apps, settings).

    Canonical alias for: navig backup export
    The inverse of: navig backup import

    Examples:
        navig backup config
        navig backup config --format json --output ~/my-backup.json
        navig backup config --include-secrets --encrypt
    """
    obj = ctx.obj or {}
    from navig.commands.config_backup import export_config

    export_config(
        {
            "output": output,
            "format": format,
            "include_secrets": include_secrets,
            "encrypt": encrypt,
            "password": password,
            "yes": obj.get("yes", False),
            "confirm": obj.get("confirm", False),
            "json": obj.get("json", False),
        }
    )


@backup_app.command("watch")
def backup_watch(
    path: str = typer.Argument(..., help="Folder the backups land in (a UNC share works, e.g. //nas/share/dir)."),
    name: str = typer.Option("", "--name", help="Label for the alert (default: the folder name)."),
    max_age_hours: float = typer.Option(30.0, "--max-age-hours", help="Older than this = stale."),
    pattern: str = typer.Option("*", "--pattern", help="Only files matching this glob count."),
    notify: bool = typer.Option(
        False, "--notify", help="Send a system alert when it turns stale, and an all-clear when it recovers."),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Is the newest backup in PATH fresh? Exit 0 fresh, 1 stale/unreachable.

    Catches every silent failure the same way — share not mounted, timer dead,
    box off: no new file. With --notify it alerts once per edge (state in
    <data_dir>/backup_watch.json), so a daily scheduled run never repeats itself.
    """
    import asyncio
    from dataclasses import asdict

    from navig import backup_watch as bw
    from navig.platform import paths
    from navig.platform.paths import resolve_user_path

    folder = resolve_user_path(path)
    label = name or folder.name or str(folder)
    verdict = bw.check(folder, name=label, max_age_hours=max_age_hours, pattern=pattern)
    state_file = paths.data_dir() / "backup_watch.json"
    edge = bw.latch(verdict, state_file) if notify else None
    notify_error: str | None = None
    if edge:
        from navig.notify.router import dispatch

        if edge == "stale":
            title, body, prio = f"Backup stale: {label}", f"{verdict.reason}\n{verdict.path}", "high"
        else:
            title, body, prio = (f"Backup fresh again: {label}",
                                 f"newest: {verdict.newest} ({verdict.age_hours} h old)", "normal")
        try:
            result = asyncio.run(dispatch("system_alert", title, body, priority=prio))
            attempted = (result or {}).get("channels") or []
            if attempted and not any(c.get("ok") for c in attempted):
                raise RuntimeError("; ".join(f"{c.get('channel')}: {c.get('detail')}" for c in attempted))
        except Exception as exc:  # noqa: BLE001 — the exit code still tells the truth
            # Nothing was delivered: keep the edge so the next run alerts again.
            bw.unlatch(verdict, state_file)
            notify_error = str(exc)
            if not json_out:  # in --json mode stdout must stay one JSON document
                ch.warning(f"alert not sent: {exc}")
    if json_out:
        payload = {**asdict(verdict), "edge": edge}
        if notify_error is not None:
            payload["notify_error"] = notify_error
        ch.console.print_json(json.dumps(payload))
    elif verdict.ok:
        ch.success(f"{label}: fresh — {verdict.newest} ({verdict.age_hours} h old)")
    else:
        ch.error(f"{label}: {verdict.reason}", verdict.path)
    if not verdict.ok:
        raise typer.Exit(1)
