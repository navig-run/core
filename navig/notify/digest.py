"""The daily digest: what sources set to "digest" had to say since the last one.

The policy gate already filed each of those messages in the Feed with the rule ``digest``;
once a day, at ``digest_time`` on the operator's clock, :func:`flush` sends one message
per destination that lists them. Nothing is queued anywhere else, so a digest can be
missed but never duplicated: the day and the last row covered are claimed in one
transaction before anything is sent, and handed back only when Telegram refused it.

The effective policy is read again at send time. A source paused, muted or switched off
since then is left out — its messages stay in the Feed.
"""

from __future__ import annotations

import json
import logging
import time
from html import escape
from typing import Any

logger = logging.getLogger("navig.notify.digest")

_STATE = "digest:state"
_RETRY_S = 900.0
#: Titles shown per source; the rest is a count.
_PER_TYPE = 5
#: A source first set to digest after a long outage must not send months of news.
_MAX_AGE_DAYS = 3


def flush(now: float | None = None) -> int:
    """Send today's digest if it is due. Returns how many messages went out."""
    from navig.notify import clock, prefs, store

    now = time.time() if now is None else now
    settings = prefs.get_settings()
    local = clock.local_now(now)
    if not settings["master_enabled"] or local.strftime("%H:%M") < settings["digest_time"]:
        return 0
    if clock.quiet_active(settings, now):
        return 0  # the first tick after quiet hours sends it
    today = local.date().isoformat()
    claimed = _claim(today, now)
    if claimed is None:
        return 0
    before, after = claimed
    rows = store.conn().execute(
        "SELECT rowid AS seq, id, type, title, data FROM notify_feed "
        "WHERE rowid > ? AND rowid <= ? AND data LIKE '%\"digest\"%' "
        "AND julianday(created_at) >= julianday('now', ?) ORDER BY rowid",
        (before, after, f"-{_MAX_AGE_DAYS} days"),
    ).fetchall()
    groups: dict[Any, list[Any]] = {}
    for row in rows:
        if _held_for_digest(row) and _still_wanted(row["type"], now):
            groups.setdefault(_destination(row["type"]), []).append(row)
    sent = 0
    failed = False
    for group in groups.values():
        if _send(group):
            sent += 1
        else:
            failed = True
    if failed:
        # Rows that did go out are marked delivered, so the retry skips them.
        _put({"day": "", "cursor": before, "retry_at": now + _RETRY_S})
    return sent


def _claim(today: str, now: float) -> tuple[int, int] | None:
    """Take today's digest: ``(first row not covered yet - 1, last row)``, or None."""
    from navig.notify import store
    from navig.storage.tx_helpers import begin_immediate

    store.init_db()
    c = store.conn()
    with begin_immediate(c):
        row = c.execute("SELECT value FROM notify_settings WHERE key = ?", (_STATE,)).fetchone()
        try:
            state = json.loads(row["value"]) if row else {}
        except (ValueError, TypeError):
            state = {}
        if state.get("day") == today or now < float(state.get("retry_at") or 0):
            return None
        last = int(c.execute("SELECT COALESCE(MAX(rowid), 0) AS n FROM notify_feed").fetchone()["n"])
        _write(c, {"day": today, "cursor": last})
    return int(state.get("cursor") or 0), last


def _put(state: dict[str, Any]) -> None:
    from navig.notify import store

    c = store.conn()
    with c:
        _write(c, state)


def _write(c: Any, state: dict[str, Any]) -> None:
    c.execute(
        "INSERT INTO notify_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_STATE, json.dumps(state)),
    )


def _record(row: Any) -> dict[str, Any]:
    try:
        rec = json.loads(row["data"] or "{}").get("_tg")
    except (ValueError, TypeError, AttributeError):
        rec = None
    return rec if isinstance(rec, dict) else {}


def _held_for_digest(row: Any) -> bool:
    rec = _record(row)
    return rec.get("outcome") == "suppressed" and rec.get("rule") == "digest"


def _still_wanted(type_key: str, now: float) -> bool:
    from navig.notify import policy, prefs

    return "telegram" in prefs.enabled_channels(type_key) and (
        policy.get(type_key, now=now)["paused_until"] is None
    )


def _destination(type_key: str) -> tuple[int, int | None] | None:
    from navig.notify import telegram_routes

    route = telegram_routes.get_route(type_key)
    return (route.chat_id, route.thread_id) if route else None


def render(rows: list[Any]) -> str:
    """One message, grouped by source; the same headline twice is one line with a count."""
    from navig.core import i18n
    from navig.notify.telegram_routes import _type_label
    from navig.notify.types import emoji_for_type

    by_type: dict[str, dict[str, int]] = {}
    for row in rows:
        titles = by_type.setdefault(row["type"], {})
        titles[row["title"]] = titles.get(row["title"], 0) + 1
    out = [f"🗞 <b>{escape(i18n.t('tg.digest.heading'))}</b> · {escape(i18n.t_n('tg.digest.title', len(rows)))}"]
    for type_key, titles in by_type.items():
        out.append(f"\n{emoji_for_type(type_key)} <b>{escape(_type_label(type_key))}</b>")
        shown = list(titles.items())[:_PER_TYPE]
        out += [f"• {escape(t[:120])}{f' ×{n}' if n > 1 else ''}" for t, n in shown]
        rest = sum(titles.values()) - sum(n for _, n in shown)
        if rest:
            out.append(escape(i18n.t("tg.digest.more", n=rest)))
    return "\n".join(out)


def _send(rows: list[Any]) -> bool:
    from navig.notify import feed, telegram_routes

    types = list(dict.fromkeys(r["type"] for r in rows))
    # Sent under a private source's name when the group holds one, so a chat that refuses
    # it never makes those titles fall back to another chat.
    key = next((t for t in types if telegram_routes.is_sensitive(t)), types[0])
    ok, detail = telegram_routes.deliver(
        key, render(rows), fallback_chat_id=telegram_routes.default_chat_id()
    )
    if not ok:
        logger.warning("digest was not delivered: %s", detail)
        return False
    for row in rows:
        rec = _record(row)
        feed.update_data(row["id"], {"_tg": {**rec, "outcome": "accepted", "rule": "", "detail": "in the daily digest"}})
    return True
