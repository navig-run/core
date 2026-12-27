"""
Crash Handler for NAVIG CLI.

Handles uncaught exceptions by:
1. Logging full details to a local crash log file.
2. Printing a user-friendly error message (unless --debug is on).
3. Providing an export mechanism for bug reporting.

No telemetry or automatic reporting is performed.
"""

from __future__ import annotations

import json
import os
import platform
import re
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from navig.platform.paths import config_dir

# Environment variable to force debug mode
ENV_DEBUG_VAR = "NAVIG_DEBUG"

# Maximum number of crash logs to retain
_MAX_CRASH_LOGS = 10

# A command word, as opposed to an argument the operator typed.
_VERB_RE = re.compile(r"[a-z][a-z0-9-]{0,24}")


def _write_plain_crash_notice(err_type: str, msg: str, log_path: Path | None) -> None:
    """Last-resort crash notice: the rich path may itself be what failed.

    ``_print_friendly_error`` was guarded by ``except ImportError`` only, so a dead
    stderr — the very failure that produced the crash — raised a SECONDARY crash from
    inside the handler and replaced the original exception. Write to whichever stream
    still accepts bytes, and never raise.
    """
    lines = [
        f"\n💥 Navig encountered an unexpected error ({err_type})\n",
        f"   {msg}\n\n",
    ]
    if log_path:
        lines.append(f"Crash details saved to: {log_path}\n")
    lines.extend(
        [
            "Tip: Run with --debug for full details.\n",
            "     Or run 'navig crash export' to create a report for GitHub.\n\n",
        ]
    )
    text = "".join(lines)
    for stream in (sys.stderr, sys.__stderr__):
        if stream is None:
            continue
        try:
            stream.write(text)
            stream.flush()
            return
        except (OSError, ValueError):
            continue


def _canonical_log_dir() -> Path:
    """The one log directory: ``paths.log_dir()`` (``%LOCALAPPDATA%\\navig\\logs`` on Windows).

    Crash dumps used to be written to ``<config>/logs``, a second log root that nothing
    else pruned — so ``navig crash`` and the doctor looked in the canonical directory
    while the dumps landed somewhere else.
    """
    try:
        from navig.platform.paths import log_dir as _log_dir

        return _log_dir()
    except Exception:  # noqa: BLE001 — a crash handler must never crash
        return config_dir() / "logs"


class CrashHandler:
    def __init__(self) -> None:
        self._debug_mode = os.environ.get(ENV_DEBUG_VAR, "0") == "1"
        self._log_dir: Path | None = None

    def enable_debug(self) -> None:
        """Enable debug mode programmatically."""
        self._debug_mode = True
        os.environ[ENV_DEBUG_VAR] = "1"

    @property
    def is_debug(self) -> bool:
        return self._debug_mode

    def _get_log_dir(self) -> Path:
        """Resolve the log directory without crashing if config is broken."""
        if self._log_dir is not None:
            return self._log_dir

        log_dir = _canonical_log_dir()

        try:
            log_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # Directory creation failed (permissions, read-only FS, etc.)

        self._log_dir = log_dir
        return log_dir

    def handle_exception(self, exc: Exception) -> None:
        """Main entry point for handling CLI exceptions."""
        log_path = self._log_crash_to_file(exc)

        if self.is_debug:
            traceback.print_exc()
        else:
            self._print_friendly_error(exc, log_path)

        sys.exit(1)

    def _log_crash_to_file(self, exc: Exception) -> Path | None:
        """Write crash details to a JSON log file. Returns the log path or None."""
        try:
            now = datetime.now(timezone.utc)
            log_dir = self._get_log_dir()
            log_path = log_dir / f"crash-{now.strftime('%Y%m%d-%H%M%S')}.json"

            sys_info: dict[str, Any] = {
                "platform": sys.platform,
                # python_version() is a pure string format — no WMI calls on Windows.
                "python": platform.python_version(),
                "argv": sys.argv,
                "cwd": str(Path.cwd()),
                "env_debug": os.environ.get(ENV_DEBUG_VAR),
            }

            try:
                from navig import __version__

                sys_info["version"] = __version__
            except ImportError:
                sys_info["version"] = "unknown"

            crash_data: dict[str, Any] = {
                "timestamp": now.isoformat(),
                "exception_type": type(exc).__name__,
                "exception_message": str(exc),
                "traceback": "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                ),
                "system": sys_info,
            }

            from navig.core.yaml_io import atomic_write_text

            atomic_write_text(log_path, json.dumps(crash_data, indent=2))

            self._cleanup_old_logs(log_dir)
            return log_path

        except Exception as write_exc:
            sys.stderr.write(f"Failed to write crash log: {write_exc}\n")
            return None

    def _cleanup_old_logs(self, log_dir: Path) -> None:
        """Keep only the _MAX_CRASH_LOGS most recent crash logs."""
        try:
            logs = sorted(
                log_dir.glob("crash-*.json"), key=lambda p: p.stat().st_mtime
            )
            for oldest in logs[:-_MAX_CRASH_LOGS]:
                oldest.unlink(missing_ok=True)
        except OSError:
            pass  # Ignore cleanup failures silently

    def _print_friendly_error(self, exc: Exception, log_path: Path | None) -> None:
        """Print a user-friendly error to stderr."""
        err_type = type(exc).__name__
        msg = str(exc)

        try:
            from rich.console import Console

            console = Console(stderr=True)
            console.print()
            console.print(
                f"[bold red]💥 Navig encountered an unexpected error ({err_type})[/bold red]"
            )
            console.print(f"   [red]{msg}[/red]")
            console.print()
            if log_path:
                console.print(f"[dim]Crash details saved to: {log_path}[/dim]")
            console.print(
                "[yellow]Tip:[/yellow] Run with [bold]--debug[/bold] for full details."
            )
            console.print(
                "     Or run [bold]navig crash export[/bold] to create a report for GitHub."
            )
            console.print()
        except Exception:  # noqa: BLE001 — the handler must survive its own reporting
            _write_plain_crash_notice(err_type, msg, log_path)

    def recent_crashes(self, hours: float = 24) -> list[dict[str, Any]]:
        """Crashes of the last *hours*, grouped by cause, the most frequent first.

        Each group has ``error``, ``command``, ``count`` and ``last``. The command is only its
        verb words: an argument can be a message, a path or a secret.
        """
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for path in sorted(self._get_log_dir().glob("crash-*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                when = datetime.fromisoformat(data["timestamp"])
                if when < since:
                    continue
                lines = str(data.get("exception_message") or "").strip().splitlines()
                error = str(data["exception_type"]) + (f": {lines[0][:100]}" if lines else "")
                words: list[str] = []
                for token in (data.get("system") or {}).get("argv", [])[1:3]:
                    if not _VERB_RE.fullmatch(str(token)):
                        break
                    words.append(str(token))
            except (OSError, ValueError, KeyError, TypeError):
                continue  # one unreadable report must not hide the others
            command = " ".join(["navig", *words])
            group = groups.setdefault(
                (error, command), {"error": error, "command": command, "count": 0, "last": when}
            )
            group["count"] += 1
            group["last"] = max(group["last"], when)
        return sorted(groups.values(), key=lambda g: (g["count"], g["last"]), reverse=True)

    def get_latest_crash_report(self) -> dict[str, Any] | None:
        """Return the content of the most recent crash log, or None."""
        try:
            log_dir = self._get_log_dir()
            logs = sorted(
                log_dir.glob("crash-*.json"),
                key=lambda p: p.stem,
                reverse=True,
            )
            if not logs:
                return None
            return json.loads(logs[0].read_text(encoding="utf-8"))
        except Exception:
            return None


# Module-level singleton
crash_handler = CrashHandler()
