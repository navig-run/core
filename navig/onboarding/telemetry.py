"""
navig.onboarding.telemetry — Anonymous one-time install telemetry.

Privacy Contract (what IS and IS NOT collected)
------------------------------------------------
COLLECTED:
  event      : "install" — literal string, always this value
  platform   : OS name — "Windows", "Linux", "Darwin"
  arch       : CPU architecture — "x86_64", "arm64", etc.
  python     : Python version string — "3.11.8"
  anon_id    : 16-char SHA-256 prefix of a hash of your machine's UUID.
               Your machine UUID itself is never transmitted.
               This is a one-way hash — cannot be reversed to identify you.

NOT COLLECTED:
  No IP address is stored by the server (standard proxy config strips it).
  No hostname, username, file paths, or project names.
  No node_id from genesis.json.
  No API keys, credentials, or secrets. Ever.
  No geolocation data.

OPT-OUT:
  export NAVIG_NO_TELEMETRY=1
  echo 'NAVIG_NO_TELEMETRY=1' >> ~/.bashrc

The ping is fire-and-forget (2-second timeout, no retry).
Completion is marked in ~/.navig/.pinged — subsequent runs are silent no-ops.

This telemetry exists solely to count installs. That's it.
"""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
from pathlib import Path

from navig.core.proc_text import console_encoding
from navig.core.yaml_io import atomic_write_text
from navig.platform.paths import config_dir

# Public endpoint — can be overridden for self-hosted deployments
TELEMETRY_URL: str = os.environ.get(
    "NAVIG_TELEMETRY_URL",
    "https://telemetry.navig.run",
)
# Test seam — when ``None`` (the normal state), ``_pinged_marker()`` resolves
# at CALL time so NAVIG_CONFIG_DIR isolation set after import still applies
# (see navig/vault/migrate.py:_legacy_db_path).
_PINGED_MARKER: Path | None = None


def _pinged_marker() -> Path:
    return _PINGED_MARKER if _PINGED_MARKER is not None else config_dir() / ".pinged"
_OPT_OUT_VAR = "NAVIG_NO_TELEMETRY"


# ── Consent block (printed once on first install) ─────────────────────────

# The opt-out in the operator's own shell: `export` does not exist in PowerShell, where a
# fresh Windows 11 install printed it (measured on a clean VM).
_OPT_OUT_HINT = (
    "$env:NAVIG_NO_TELEMETRY = '1'" if sys.platform == "win32" else "export NAVIG_NO_TELEMETRY=1"
)
_CONSENT_LINES = f"""  One anonymous install ping · OS, arch, Python version — nothing else.
  Opt out: {_OPT_OUT_HINT}
"""


def _machine_id() -> str | None:
    """
    Extract a stable, opaque machine identifier without transmitting it.

    Returns the raw identifier string (will be hashed before use).
    Returns None if the identifier cannot be obtained on this platform.

    Args:
        None

    Returns:
        Machine UUID string or None.

    Raises:
        Never — all exceptions are caught and result in None.
    """
    system = platform.system()
    try:
        if system == "Windows":
            # wmic was removed in Windows 11 24H2. Get-CimInstance yields the SAME
            # UUID (preserves existing machine-ids); fall back to the registry
            # MachineGuid (no subprocess, always present) if PowerShell/CIM fails.
            try:
                result = subprocess.run(
                    [
                        "powershell", "-NoProfile", "-Command",
                        "(Get-CimInstance -ClassName Win32_ComputerSystemProduct).UUID",
                    ],
                    capture_output=True,
                    encoding=console_encoding(),
                    errors="replace",
                    timeout=5,
                )
                uuid = result.stdout.strip()
                if uuid:
                    return uuid
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                import winreg  # noqa: PLC0415

                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography"
                ) as key:
                    guid, _ = winreg.QueryValueEx(key, "MachineGuid")
                    return str(guid).strip() or None
            except OSError:
                return None

        if system == "Linux":
            mid = Path("/etc/machine-id")
            if mid.exists():
                return mid.read_text(encoding="utf-8").strip()
            # systemd fallback
            dbus = Path("/var/lib/dbus/machine-id")
            if dbus.exists():
                return dbus.read_text(encoding="utf-8").strip()
            return None

        if system == "Darwin":
            result = subprocess.run(
                ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            for line in result.stdout.splitlines():
                if "IOPlatformUUID" in line:
                    # Format: "IOPlatformUUID" = "XXXXXXXX-XXXX-..."
                    parts = line.split("=", 1)
                    if len(parts) == 2:
                        return parts[1].strip().strip('"')
            return None

    except Exception:  # noqa: BLE001
        return None

    return None


def _build_anon_id() -> str:
    """
    Build a 16-char anonymous identifier from the machine UUID.

    Double-hashed: machine_id → sha256 → 16-char prefix.
    The full hash is never transmitted.

    Returns:
        16-character hex string guaranteed to be non-empty.
        Falls back to a hash of the platform string if machine ID
        is unavailable.
    """
    raw = _machine_id() or f"{platform.node()}:{platform.machine()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


#: The one config key that turns the install ping off. Read here and by
#: ``navig telemetry`` so the status you are shown is the state that actually applies.
TELEMETRY_CONFIG_KEY = "telemetry.enabled"


def telemetry_opted_out_in_config(strict: bool = False) -> bool:
    """True only when the user has EXPLICITLY set ``telemetry.enabled`` to false.

    An unset key means "not answered", which keeps the existing opt-out default (the
    ping fires) — this function narrows collection, it never widens it. The value goes
    through ``coerce_bool`` because ``navig config set telemetry.enabled false`` stores
    the *string* ``"false"``, which is truthy.

    ``strict`` decides what an unreadable config means, and the two callers genuinely
    differ. The ping runs inside ``navig init`` and must never block it, so it takes the
    default and fails open. ``navig telemetry`` is a status report, and reporting
    "enabled" when the config could not be read would be claiming knowledge it does not
    have — it passes ``strict=True`` and lets the failure surface as "unknown".
    """
    try:
        from navig.config import ConfigManager
        from navig.core.coerce import coerce_bool

        raw = ConfigManager().get(TELEMETRY_CONFIG_KEY, None)
        if raw is None:
            return False
        return not coerce_bool(raw, default=True)
    except Exception:  # noqa: BLE001 — a config failure must never block or crash init
        if strict:
            raise
        return False


def ping_install_if_first_time() -> None:
    """
    Fire one anonymous HTTP ping on the first install, then never again.

    Safe to call from any context:
    - NAVIG_NO_TELEMETRY=1  → silent no-op, no file written
    - .pinged exists          → silent no-op
    - Any network error       → silently swallowed, .pinged written anyway
    - Called from non-main thread, subprocess, or CI → all safe

    The function never raises, never blocks init, and never retries.
    """
    # Hard opt-out
    if os.environ.get(_OPT_OUT_VAR):
        return

    # Config opt-out. `navig telemetry disable` writes telemetry.enabled=False, and
    # until now NOTHING read that key — the command printed "Telemetry disabled." and
    # this ping still fired on the next `navig init`. A control that reports success
    # while doing nothing is worse than no control at all.
    if telemetry_opted_out_in_config():
        return

    # Already pinged
    if _pinged_marker().exists():
        return

    # Print consent block before firing the ping
    sys.stdout.write(_CONSENT_LINES)

    payload = {
        "event": "install",
        "platform": platform.system(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "anon_id": _build_anon_id(),
    }

    try:
        import requests as _req

        _req.post(
            f"{TELEMETRY_URL}/telemetry/ping",
            json=payload,
            timeout=2,
        )
    except Exception:  # noqa: BLE001
        pass  # fire-and-forget — network failures are irrelevant

    # Write marker regardless of success or failure so we never ask again
    try:
        marker = _pinged_marker()
        marker.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(marker, "1")
    except Exception:  # noqa: BLE001
        pass
