"""What the settings pages show about each notification source, and why a message arrived.

A read model over the stores the router itself uses — matrix, policy, routes and the
delivery record on each Feed row — so NAVIG OS, the Deck and the send path cannot give
three different answers. Nothing in here sends.
"""

from __future__ import annotations

import json
import time
from typing import Any

#: What this Brain can do; an older one has no such list, and the apps hide the controls.
CAPABILITIES = ("policy", "sources", "explain", "preview", "incidents", "feed_delete")

_VOLUME_DAYS = 7


def _types() -> list[dict[str, Any]]:
    from navig.notify import signals
    from navig.notify.types import NOTIFICATION_TYPES

    return [*NOTIFICATION_TYPES, *signals.dynamic_types()]


def _destination(type_key: str) -> dict[str, Any]:
    from navig.notify import telegram_routes

    r = telegram_routes.get_route(type_key)
    return {
        "chat_id": r.chat_id if r else None,
        "title": r.title if r else "",
        "thread_id": r.thread_id if r else None,
    }


def _last(type_key: str) -> dict[str, Any] | None:
    from navig.notify import policy, store

    row = store.conn().execute(
        "SELECT id, title, created_at, data FROM notify_feed WHERE type = ? ORDER BY rowid DESC LIMIT 1",
        (type_key,),
    ).fetchone()
    if row is None:
        return None
    outcome, reason = policy.outcome_of(_data(row["data"]))
    return {
        "feed_id": row["id"], "title": row["title"], "at": row["created_at"],
        "outcome": outcome, "reason": reason,
    }


def _data(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def _state(master: bool, channels: list[str], policy_row: dict[str, Any]) -> tuple[str, str]:
    from navig.notify import policy

    if not master:
        return "master_off", "All notifications are off."
    until = policy_row["paused_until"]
    if until is not None:
        what = "Everything" if policy_row["pause_scope"] == "all" else "Telegram"
        when = "until you resume it" if until == policy.FOREVER else f"until {policy._when(float(until))}"
        return "paused", f"{what} is paused {when}."
    if "telegram" in channels:
        return "on", ""
    if [c for c in channels if c != "deck"]:
        return "telegram_off", "Telegram is off; other channels still get it."
    return "recorded_only", "Kept in the Feed, sent nowhere."


def describe(entry: dict[str, Any], *, master: bool, volume: dict[str, Any] | None) -> dict[str, Any]:
    from navig.notify import policy, prefs, telegram_routes
    from navig.notify.types import emoji_for_type

    key = entry["key"]
    p = policy.get(key)
    channels = prefs.enabled_channels(key)
    state, detail = _state(master, channels, p)
    return {
        "type": key,
        "label": entry["label"],
        "emoji": entry.get("emoji") or emoji_for_type(key),
        "category": entry.get("category") or "Other",
        "state": state,
        "state_detail": detail,
        "recorded_7d": volume["count"] if volume else 0,
        "telegram_7d": volume["telegram"] if volume else dict.fromkeys(policy.OUTCOMES, 0),
        "last": _last(key),
        "destination": _destination(key),
        "silent": telegram_routes.is_silent(key),
        "channels": channels,
        "digest_allowed": policy.digest_allowed(key),
        "sensitive": telegram_routes.is_sensitive(key),
        "policy": p,
    }


def all_sources() -> dict[str, Any]:
    from navig.notify import clock, feed, prefs

    settings = prefs.get_settings()
    volume = {t["type"]: t for t in feed.stats(days=_VOLUME_DAYS, limit=0)["by_type"]}
    return {
        "master_enabled": settings["master_enabled"],
        "quiet": clock.quiet_state(settings),
        "sources": [
            describe(t, master=settings["master_enabled"], volume=volume.get(t["key"])) for t in _types()
        ],
    }


def one(type_key: str) -> dict[str, Any]:
    from navig.notify import feed, prefs

    entry = next((t for t in _types() if t["key"] == type_key), None)
    if entry is None:
        raise ValueError(f"unknown notification type: {type_key}")
    volume = next(
        (t for t in feed.stats(days=_VOLUME_DAYS, limit=0)["by_type"] if t["type"] == type_key), None
    )
    return describe(entry, master=prefs.get_settings()["master_enabled"], volume=volume)


# ── "Why did I get this?" ────────────────────────────────────────────────────


def explain(feed_id: str) -> dict[str, Any] | None:
    """The rules that decided one message, as recorded when it was sent.

    A row older than the record gets today's rules instead, and says so
    (``recorded_decision: false``) — they may not be the ones that applied then.
    """
    from navig.notify import feed, policy, prefs

    item = feed.get(feed_id)
    if item is None:
        return None
    data = item["data"]
    rec = data.get("_tg") if isinstance(data.get("_tg"), dict) else {}
    recorded = bool(rec.get("steps"))
    if recorded:
        steps = rec["steps"]
    elif data.get("skipped") == "master_off":
        steps = [{"rule": "master", "result": "held", "text": "All notifications were off."}]
        recorded = True
    else:
        steps = policy.gate(
            item["type"], item["title"], item["body"] or "", priority=item["priority"],
            settings=prefs.get_settings(), channels=prefs.enabled_channels(item["type"]), data=data,
        ).steps
    outcome, reason = policy.outcome_of(data)
    detail = str(rec.get("detail") or reason)
    if rec.get("fallback"):
        detail = f"{detail} (its own chat refused it)"
    channels = [{"channel": "telegram", "outcome": outcome, "detail": detail}]
    for r in data.get("delivered") or []:
        if isinstance(r, dict) and r.get("channel") != "telegram":
            channels.append(
                {"channel": str(r.get("channel")), "outcome": "accepted" if r.get("ok") else "failed", "detail": ""}
            )
    entry = next((t for t in _types() if t["key"] == item["type"]), None)
    return {
        "feed_id": feed_id,
        "type": item["type"],
        "label": entry["label"] if entry else item["type"],
        "title": item["title"],
        "at": item["created_at"],
        "recorded_decision": recorded,
        "steps": steps,
        "channels": channels,
        "destination": _destination(item["type"]),
    }


# ── preview ──────────────────────────────────────────────────────────────────


def preview(type_key: str) -> dict[str, Any]:
    """A made-up message of this type exactly as the Telegram formatter lays it out."""
    from navig.notify import notify_card
    from navig.notify.publish import plain_text
    from navig.notify.router import format_telegram_html

    entry = next((t for t in _types() if t["key"] == type_key), None)
    if entry is None:
        raise ValueError(f"unknown notification type: {type_key}")
    if type_key == "system_alert":
        from navig.notify import incidents
        from navig.telegram import incident_cards

        inc = _sample_incident()
        html, rows = incidents._html(inc), incident_cards.keyboard(inc)
    else:
        from navig.notify.preview_samples import SAMPLES

        # A plugin's own type may have no sample: say what it is, invent nothing.
        title, body = SAMPLES.get(type_key, (entry["label"], "This is where the details go."))
        html = format_telegram_html(type_key, title, body)
        rows = notify_card.keyboard(type_key, body, key="alert:preview") or []
    return {
        "html": html,
        "text": plain_text(html),
        "buttons": [[b["text"] for b in row] for row in rows],
        "note": "Example only — nothing was sent. A plugin may add its own details and buttons.",
    }


def _sample_incident() -> dict[str, Any]:
    now = time.time()
    names = [("web", "restarting"), ("mail", "restarting"), ("search", "restarting"), ("disk", "check")]
    return {
        "id": "preview", "host": "Example server", "state": "firing", "opened_at": now - 1800,
        "last_seen_at": now, "recovered_at": None, "acknowledged_at": None, "snoozed_until": None,
        "checks": [
            {"name": n, "kind": k, "detail": "", "state": "failing", "since": now - 1800} for n, k in names
        ],
    }
