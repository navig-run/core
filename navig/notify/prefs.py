"""Notification preferences — the per-type×channel routing matrix, global
settings (master toggle, quiet hours, briefing schedule), and per-channel
delivery targets. All persisted in notify.db."""

from __future__ import annotations

from typing import Any

from navig.core.coerce import coerce_bool
from navig.notify import store
from navig.notify.types import CHANNEL_KEYS, TYPE_KEYS

# ── Matrix ───────────────────────────────────────────────────────────────────

def get_matrix() -> dict[str, dict[str, bool]]:
    """Return {type: {channel: enabled}} for every type/channel."""
    store.init_db()
    rows = store.conn().execute("SELECT type, channel, enabled FROM notify_matrix").fetchall()
    out: dict[str, dict[str, bool]] = {t: dict.fromkeys(CHANNEL_KEYS, False) for t in TYPE_KEYS}
    for r in rows:
        out.setdefault(r["type"], {})[r["channel"]] = bool(r["enabled"])
    return out


def is_enabled(type_key: str, channel: str) -> bool:
    store.init_db()
    r = store.conn().execute(
        "SELECT enabled FROM notify_matrix WHERE type = ? AND channel = ?",
        (type_key, channel),
    ).fetchone()
    return bool(r["enabled"]) if r else False


def enabled_channels(type_key: str) -> list[str]:
    store.init_db()
    rows = store.conn().execute(
        "SELECT channel FROM notify_matrix WHERE type = ? AND enabled = 1", (type_key,)
    ).fetchall()
    return [r["channel"] for r in rows]


def _is_known_type(type_key: str) -> bool:
    # Static taxonomy + dynamic per-source Signals rows (signal:<source>).
    return type_key in TYPE_KEYS or type_key.startswith("signal:")


def set_cell(type_key: str, channel: str, enabled: bool) -> None:
    if not _is_known_type(type_key) or channel not in CHANNEL_KEYS:
        raise ValueError("unknown notification type or channel")
    store.init_db()
    c = store.conn()
    with c:
        c.execute(
            "INSERT INTO notify_matrix (type, channel, enabled) VALUES (?, ?, ?) "
            "ON CONFLICT(type, channel) DO UPDATE SET enabled = excluded.enabled",
            (type_key, channel, 1 if enabled else 0),
        )


def seed_type(type_key: str, default_channels: list[str]) -> None:
    """Create matrix rows for a dynamic type (e.g. a new signal source).

    Idempotent — INSERT OR IGNORE preserves any toggles the user already set.
    """
    store.init_db()
    defaults = set(default_channels or [])
    c = store.conn()
    with c:
        for ch in CHANNEL_KEYS:
            c.execute(
                "INSERT OR IGNORE INTO notify_matrix (type, channel, enabled) VALUES (?, ?, ?)",
                (type_key, ch, 1 if ch in defaults else 0),
            )


def delete_type(type_key: str) -> None:
    """Drop all matrix rows for a dynamic type (when its source is removed)."""
    store.init_db()
    c = store.conn()
    with c:
        c.execute("DELETE FROM notify_matrix WHERE type = ?", (type_key,))


# ── Settings + targets ───────────────────────────────────────────────────────

def get_settings() -> dict[str, Any]:
    store.init_db()
    rows = store.conn().execute("SELECT key, value FROM notify_settings").fetchall()
    raw = {r["key"]: r["value"] for r in rows}

    def _bool(k: str) -> bool:
        # Values persist as "1"/"0" (see set_setting); coerce_bool also tolerates any
        # legacy true/false/yes/no/on/off row, case-insensitively.
        return coerce_bool(raw.get(k, "0"))

    def _int(k: str, default: int) -> int:
        try:
            return int(raw.get(k, default))
        except (TypeError, ValueError):
            return default

    return {
        "master_enabled": _bool("master_enabled"),
        "quiet_hours_enabled": _bool("quiet_hours_enabled"),
        "quiet_hours_start": _int("quiet_hours_start", 23),
        "quiet_hours_end": _int("quiet_hours_end", 7),
        "briefing_enabled": _bool("briefing_enabled"),
        "briefing_times": [t for t in (raw.get("briefing_times", "") or "").split(",") if t.strip()],
        "briefing_channels": [c for c in (raw.get("briefing_channels", "") or "").split(",") if c.strip()],
        "sms_webhook_url": raw.get("sms_webhook_url", "") or "",
        # "" = automatic: the user profile's zone, else the host's (navig.notify.clock).
        "timezone": raw.get("timezone", "") or "",
        # When the held "digest" notifications of the day are sent, operator time.
        "digest_time": raw.get("digest_time", "") or "08:30",
        # A separate message when an incident clears (its own card always says so).
        "recovery_notices": coerce_bool(raw.get("recovery_notices", "1"), default=True),
        "pushover_emergency": raw.get("pushover_emergency", "high") or "high",
        "pushover_sound": raw.get("pushover_sound", "") or "",
        # "" = calls off (an install must opt in — they cost money).
        "pushover_call_min": raw.get("pushover_call_min", "") or "",
        "targets": {
            ch: raw.get(f"target_{ch}", "") or "" for ch in CHANNEL_KEYS if ch != "deck"
        },
    }


def set_setting(key: str, value: Any) -> None:
    """Set a scalar setting. Lists (briefing_times/channels) are comma-joined."""
    store.init_db()
    allowed = {
        "master_enabled", "quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end",
        "briefing_enabled", "briefing_times", "briefing_channels",
        "sms_webhook_url", "sms_webhook_base",
        "timezone", "digest_time", "recovery_notices",
        "pushover_emergency", "pushover_sound", "pushover_escalate_min",
        # Voice escalation: when an unacknowledged emergency is telephoned, and
        # which Twilio number it comes from (discovered once, then cached).
        "pushover_call_min", "call_from_number",
    }
    allowed |= {f"target_{ch}" for ch in CHANNEL_KEYS}
    if key not in allowed:
        raise ValueError(f"unknown setting: {key}")
    value = _checked(key, value)
    if isinstance(value, bool):
        value = "1" if value else "0"
    elif isinstance(value, (list, tuple)):
        value = ",".join(str(v).strip() for v in value if str(v).strip())
    else:
        value = str(value)
    c = store.conn()
    with c:
        c.execute(
            "INSERT INTO notify_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _checked(key: str, value: Any) -> Any:
    """Refuse a value that would silently disable the thing it configures."""
    if key == "timezone" and str(value or "").strip():
        from navig.notify import clock

        clock.parse_zone(str(value))
        return str(value).strip()
    if key == "timezone":
        return ""
    if key == "digest_time":
        import re

        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", str(value or "").strip()):
            raise ValueError("Use a time like 08:30.")
        return str(value).strip()
    if key in ("quiet_hours_start", "quiet_hours_end"):
        try:
            hour = int(value)
        except (TypeError, ValueError):
            hour = -1
        if not 0 <= hour <= 23:
            raise ValueError("Quiet hours start and end are hours from 0 to 23.")
        return hour
    return value


def get_target(channel: str) -> str:
    store.init_db()
    r = store.conn().execute(
        "SELECT value FROM notify_settings WHERE key = ?", (f"target_{channel}",)
    ).fetchone()
    return (r["value"] if r else "") or ""


def get_raw(key: str, default: str = "") -> str:
    store.init_db()
    r = store.conn().execute("SELECT value FROM notify_settings WHERE key = ?", (key,)).fetchone()
    return (r["value"] if r else default) or default
