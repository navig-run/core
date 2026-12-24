"""The operator's clock, for quiet hours, briefings and "until tomorrow".

The Brain usually runs on a server, and a server's clock is often UTC while the person
it writes to is not. Quiet hours read ``datetime.now().hour``, so "23 to 7" silenced the
wrong hours for anyone whose host was in another zone.

The zone, in order: the notification setting ``timezone`` → the timezone in the user
profile → the host's own zone. Everything is computed from UTC instants, so a skipped
or repeated daylight-saving hour needs no special case.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

logger = logging.getLogger("navig.notify.clock")

#: What quiet hours never hold back, as the router applies them.
QUIET_EXCEPTIONS = ("critical", "pushover_emergency")


@dataclass(frozen=True)
class Zone:
    tz: tzinfo | None  # None = the host's own zone
    name: str
    source: str  # setting | profile | system


def _utc_now() -> datetime:
    """The one seam tests freeze."""
    return datetime.now(timezone.utc)


def parse_zone(name: str) -> tzinfo:
    """An IANA zone, or ``ValueError`` with a message fit to show a person."""
    from zoneinfo import ZoneInfo

    text = (name or "").strip()
    try:
        return ZoneInfo(text)
    except Exception as exc:  # noqa: BLE001 — bad key, bad path, missing tzdata
        raise ValueError(f"Unknown timezone {text!r}. Use a name like Europe/Paris.") from exc


def zone() -> Zone:
    for source, read in (("setting", _setting), ("profile", _profile)):
        try:
            name = (read() or "").strip()
        except Exception:  # noqa: BLE001 — an unreadable preference falls through
            logger.debug("timezone %s unreadable", source, exc_info=True)
            continue
        if not name:
            continue
        try:
            return Zone(parse_zone(name), name, source)
        except ValueError:
            logger.warning("notify: ignoring the %s timezone %r — not a known zone", source, name)
    name = _system_name()
    try:
        return Zone(parse_zone(name), name, "system") if name else _host_zone()
    except ValueError:
        return _host_zone()


def _host_zone() -> Zone:
    offset = _utc_now().astimezone().strftime("%z")
    return Zone(None, f"UTC{offset[:3]}:{offset[3:5]}", "system")


def _setting() -> str:
    from navig.notify import prefs

    return prefs.get_raw("timezone")


def _profile() -> str:
    from navig.memory.user_profile import get_profile

    return str(get_profile().identity.timezone or "")


def _system_name() -> str:
    import os
    from pathlib import Path

    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
        text = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        return text
    except OSError:
        return ""


def local_now(at: float | datetime | None = None) -> datetime:
    """An aware datetime in the operator's zone (*at*: epoch seconds or aware)."""
    if at is None:
        moment = _utc_now()
    elif isinstance(at, datetime):
        moment = at
    else:
        moment = datetime.fromtimestamp(at, timezone.utc)
    return moment.astimezone(zone().tz)


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    """Equal times mean no quiet hours, not twenty-four of them."""
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end  # wraps midnight


def quiet_active(settings: dict[str, Any], at: float | datetime | None = None) -> bool:
    return bool(settings.get("quiet_hours_enabled")) and in_quiet_hours(
        local_now(at).hour, settings["quiet_hours_start"], settings["quiet_hours_end"]
    )


def quiet_state(settings: dict[str, Any]) -> dict[str, Any]:
    """What the settings pages show: effective zone, active now, next change."""
    z = zone()
    now = _utc_now()
    active = quiet_active(settings, now)
    enabled = bool(settings.get("quiet_hours_enabled")) and (
        settings["quiet_hours_start"] != settings["quiet_hours_end"]
    )
    change: datetime | None = None
    if enabled:
        # Every zone offset is a multiple of 15 minutes, so a quarter-hour walk over real
        # instants finds the exact switch — including one a clock change moved.
        step = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        for _ in range(4 * 27):
            step += timedelta(minutes=15)
            if quiet_active(settings, step) != active:
                change = step.astimezone(z.tz)
                break
    return {
        "timezone": z.name,
        "timezone_source": z.source,
        "now_local": now.astimezone(z.tz).isoformat(timespec="seconds"),
        "active": active,
        "next_change": change.isoformat(timespec="seconds") if change else None,
        "exceptions": list(QUIET_EXCEPTIONS),
    }


def next_at(hhmm: str, *, after: datetime | None = None) -> datetime | None:
    """The next instant the operator's clock reads *hhmm* (aware), or None when malformed."""
    try:
        hh, mm = (int(x) for x in str(hhmm).split(":", 1))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            return None
    except ValueError:
        return None
    base = local_now(after)
    for day in range(3):
        d = base + timedelta(days=day)
        cand = d.replace(hour=hh, minute=mm, second=0, microsecond=0, fold=0)
        # Through UTC and back: a time skipped by a clock change lands on a real instant.
        real = cand.astimezone(timezone.utc).astimezone(base.tzinfo)
        if real > base:
            return real
    return None
