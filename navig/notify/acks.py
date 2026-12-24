"""An alert the operator has seen does not come back the next time the monitor runs.

Every alert today is fire-and-forget: a unit fails, the monitor says so, the operator
reads it, fixes the unit — and the monitor's next run has already re-sent the same
words, because nothing recorded that a person had seen them. Pushover alone tracked
``acknowledged``; Telegram had no way to say "read, handled" at all.

Acknowledging says "I have seen this", never "this is fixed": NAVIG did nothing to the
host. A producer that knows which condition it reports passes its own stable key and
forgets the acknowledgement when the condition clears, so a recurrence is news again.
Everything else is keyed on the alert's own words (``alert:<digest of title and body>``):
a *different* alert — a different unit, a different number — still arrives, and because
nothing ever tells us such a condition cleared, the acknowledgement expires after
:data:`ACK_TTL_S` instead of silencing the same words for good.

A snooze is the same record with an end time. Both live in ``notify_settings`` next to
the dedupe claims, so they survive a daemon restart and every process sees them.
"""

from __future__ import annotations

import hashlib
import logging
import time

logger = logging.getLogger("navig.notify.acks")

_PREFIX = "ack:"
#: How long an acknowledgement holds when no recovery ever clears it.
ACK_TTL_S = 7 * 86400.0


def key_for(title: str, body: str) -> str:
    """The stable key for one alert's words — reworded is a new alert, by design."""
    digest = hashlib.sha1(f"{title}\n{body}".encode()).hexdigest()[:16]
    return f"alert:{digest}"


def condition_key(*parts: str) -> str:
    """A stable key for a condition the producer can name (host, metric, event)."""
    return "alert:" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def snooze(key: str, minutes: int, *, now: float | None = None) -> bool:
    """Stay quiet about *key* for *minutes*."""
    now = time.time() if now is None else now
    return _write(key, f"until:{now + minutes * 60!r}")


def acknowledge(key: str, *, now: float | None = None) -> bool:
    """Record that the operator has seen *key*. False when the record could not be written."""
    return _write(key, repr(time.time() if now is None else now))


def _write(key: str, value: str) -> bool:
    try:
        from navig.notify import store

        store.init_db()
        c = store.conn()
        with c:
            c.execute(
                "INSERT INTO notify_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_PREFIX + key, value),
            )
        return True
    except Exception:  # noqa: BLE001 — a lost ack repeats an alert; a crash costs the press
        logger.warning("acknowledging %r failed", key, exc_info=True)
        return False


def acknowledged(key: str, *, now: float | None = None) -> bool:
    """True while *key* is acknowledged or snoozed. An unreadable store answers False."""
    now = time.time() if now is None else now
    try:
        from navig.notify import store

        store.init_db()
        row = (
            store.conn()
            .execute("SELECT value FROM notify_settings WHERE key = ?", (_PREFIX + key,))
            .fetchone()
        )
        if row is None:
            return False
        value = str(row["value"])
        if value.startswith("until:"):
            return now < float(value[6:])
        return now < float(value) + ACK_TTL_S
    except Exception:  # noqa: BLE001 — better a duplicate than a swallowed alert
        logger.debug("reading the ack for %r failed", key, exc_info=True)
        return False


def forget(key: str) -> None:
    """Drop the acknowledgement — the alert is live again (used when its condition returns)."""
    try:
        from navig.notify import store

        c = store.conn()
        with c:
            c.execute("DELETE FROM notify_settings WHERE key = ?", (_PREFIX + key,))
    except Exception:  # noqa: BLE001
        logger.debug("forgetting the ack for %r failed", key, exc_info=True)


__all__ = ["acknowledge", "acknowledged", "condition_key", "forget", "key_for", "snooze"]
