"""Publish a message from a producer that renders its OWN Telegram message.

The router (:func:`navig.notify.router.dispatch`) builds the Telegram card from a
title and a body. Many producers can't use that: the TikTok card, the habits
checklist, a mail notice with its own buttons, a weigh-in prompt that waits for
a reply — each sends a hand-built Telegram message. Before this module they
called the Bot API directly, so a message existed only on Telegram: no bot, no
message; nothing in NAVIG OS; no switch to turn Telegram off for that kind.

:func:`publish_sync` / :func:`publish` give those producers the same contract as
a dispatch, without changing what the phone shows:

1. The Feed row is written first (``navig.notify.feed``), whatever is switched
   on — NAVIG OS is where every message lives. The ``deck`` cell decides whether
   it alerts (bell + toast); off ⇒ recorded read.
2. Telegram goes out only when the type's ``telegram`` cell is on, through the
   PRODUCER'S OWN ``telegram`` callable, so the message looks exactly as before.
3. Every other channel switched on for the type (Pushover, desktop toast, mail,
   Matrix…) gets the plain title + body through the router's senders.

Deliberately NOT applied here (behaviour-preserving): the router's quiet hours
and its 300 s text collapse. Producers that call this already own their timing
and their de-duplication; adding either would silently drop messages that reach
the operator today. The master switch IS honoured — off means recorded, not sent.

Never raises: a notification is a side effect of some other job.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import threading
from typing import Any, Callable

from navig.telegram import send_receipts

logger = logging.getLogger("navig.notify")

#: What a producer's Telegram sender returns: True / a truthy message id when the
#: Bot API accepted the message, False / None when it did not.
TelegramSender = Callable[[], Any]

_TAG = re.compile(r"<[^>]+>")


def plain_text(text: str) -> str:
    """Telegram HTML → plain text for the Feed (tags dropped, entities decoded)."""
    without_breaks = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.IGNORECASE)
    return html.unescape(_TAG.sub("", without_breaks)).strip()


def split_title(text: str, *, limit: int = 160) -> tuple[str, str]:
    """A message's first non-empty line as its title, the rest as its body."""
    lines = plain_text(text).splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return "", ""
    title = lines[0].strip()
    body = "\n".join(lines[1:]).strip()
    if len(title) > limit:
        body = (title[limit:] + ("\n" + body if body else "")).strip()
        title = title[:limit].rstrip() + "…"
    return title, body


def _plan(type_key: str) -> tuple[bool, list[str]]:
    """``(master_on, enabled_channels)`` for *type_key*; an unregistered type is
    deck-only (recorded, never pushed out), like the router's fallback."""
    from navig.notify import prefs

    settings = prefs.get_settings()
    if not settings["master_enabled"]:
        return False, []
    channels = prefs.enabled_channels(type_key)
    if not channels and not prefs._is_known_type(type_key):
        logger.warning("notify.publish: unregistered type %r — recorded in the Feed only", type_key)
        channels = ["deck"]
    return True, channels


def _gate(type_key, title, body, priority, channels, data):
    """The per-type policy (pause, only changes, digest…). Quiet hours stay out of it:
    these producers send at the time the operator scheduled."""
    from navig.notify import policy, prefs

    return policy.gate(
        type_key, title, body, priority=priority, settings=prefs.get_settings(),
        channels=channels, data=data, quiet=False,
    )


def _record(type_key, title, body, *, priority, data, alert, source, dedupe=None) -> dict[str, Any]:
    from navig.notify import feed

    try:
        return feed.append(
            type_key, title, body, priority=priority, data=data, source=source,
            read=not alert, dedupe=dedupe,
        )
    except Exception:  # noqa: BLE001 — the record must never cost the delivery
        logger.warning("notify.publish: could not record %r in the feed", type_key, exc_info=True)
        return {}


def _send_telegram(sender: TelegramSender | None) -> tuple[bool, str]:
    if sender is None:
        return False, "no telegram renderer"
    try:
        out = sender()
    except Exception as exc:  # noqa: BLE001
        send_receipts.note_failure(exc)
        logger.warning("notify.publish: telegram send failed: %s", exc)
        return False, str(exc)
    return bool(out), ("sent" if out else "not delivered")


async def _send_others(type_key, title, body, priority, channels, data) -> list[dict[str, Any]]:
    from navig.notify.router import _not_set_up, get_notification_router

    router = get_notification_router()
    out: list[dict[str, Any]] = []
    for ch in channels:
        if _not_set_up(ch):
            # Same rule as the router: switched on but never set up (email with no
            # recipient) is not a failed delivery. Without it every briefing's mail
            # copy was a red "email failed" and a channel-health alarm.
            out.append({"channel": ch, "ok": False, "detail": "not set up", "not_set_up": True})
            continue
        try:
            ok, detail = await router._send_one(ch, type_key, title, body, priority, data)
        except Exception as exc:  # noqa: BLE001 — one channel never blocks the next
            ok, detail = False, str(exc)
        out.append({"channel": ch, "ok": bool(ok), "detail": detail})
    return out


def _run_coro_blocking(coro) -> Any:
    """Run *coro* to completion from sync code, whether or not a loop is running
    in this thread (a sync producer called from inside the gateway)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    t = threading.Thread(target=_worker, name="navig-notify-publish", daemon=True)
    t.start()
    t.join(timeout=60)
    if "error" in box:
        raise box["error"]
    return box.get("value", [])


def _finish(
    item: dict[str, Any], results: list[dict[str, Any]], decision: Any = None, got: Any = None
) -> dict[str, Any]:
    from navig.notify import feed, health, policy, telegram_routes

    # A channel that is not set up was never tried: it leaves the results (the
    # caller's report), channel health and the "delivered" note, and is named on
    # the row instead.
    not_set_up = [r["channel"] for r in results if r.get("not_set_up")]
    results[:] = [r for r in results if not r.get("not_set_up")]
    for r in results:
        try:
            health.record(r["channel"], r["ok"], r.get("detail", ""))
        except Exception:  # noqa: BLE001
            pass
    telegram: dict[str, Any] = {}
    if decision is not None:
        kind = str(item.get("type") or "")
        telegram = policy.telegram_record(
            decision, results, got, silent=telegram_routes.is_silent(kind)
        )
        if telegram["outcome"] == "accepted" and kind:
            policy.note_sent(kind, item.get("title") or "", item.get("body") or "", item.get("data"))
    if item.get("id"):
        try:
            patch: dict[str, Any] = {
                "delivered": [{"channel": r["channel"], "ok": bool(r["ok"])} for r in results]
            }
            if telegram:
                patch["_tg"] = telegram
            if not_set_up:
                patch["not_set_up"] = not_set_up
            feed.update_data(item["id"], patch)
        except Exception:  # noqa: BLE001
            logger.debug("feed delivery note failed", exc_info=True)
    return telegram


def _payload(data, media, links, actions) -> dict[str, Any]:
    out = dict(data or {})
    for key, value in (("media", media), ("links", links), ("actions", actions)):
        if value:
            out[key] = value
    return out


def publish_sync(
    type_key: str,
    title: str,
    body: str = "",
    *,
    telegram: TelegramSender | None = None,
    priority: str = "normal",
    data: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    actions: list[dict[str, Any]] | None = None,
    source: str = "navig",
    dedupe: str | None = None,
) -> dict[str, Any]:
    """Record + deliver from sync code (a CLI, a cron child, a plugin command).

    Returns ``{type, feed_id, channels: [{channel, ok, detail}], skipped?}``.
    ``telegram`` is the producer's own sender (called only when the type's
    Telegram cell is on); it returns truthy when the Bot API accepted the message.
    ``dedupe`` makes a retried publish (the producer's own retry after a failed
    Telegram send) land on the same Feed row instead of a copy.
    """
    master_on, channels = _plan(type_key)
    record_data = _payload(data, media, links, actions)
    if not master_on:
        item = _record(type_key, title, body, priority=priority,
                       data={**record_data, "skipped": "master_off"}, alert=False, source=source,
                       dedupe=dedupe)
        return {"type": type_key, "feed_id": item.get("id"), "channels": [], "skipped": "master_off"}

    decision = _gate(type_key, title, body, priority, channels, record_data)
    channels = decision.channels
    item = _record(type_key, title, body, priority=priority, data=record_data,
                   alert="deck" in channels, source=source, dedupe=dedupe)
    got = send_receipts.Receipts()
    results: list[dict[str, Any]] = []
    if "deck" in channels:
        results.append({"channel": "deck", "ok": bool(item), "detail": item.get("id", "")})
    if "telegram" in channels:
        with send_receipts.collect(got):
            ok, detail = _send_telegram(telegram)
        results.append({"channel": "telegram", "ok": ok, "detail": detail})
    others = [c for c in channels if c not in ("deck", "telegram")]
    if others:
        try:
            results.extend(_run_coro_blocking(
                _send_others(type_key, title, body, priority, others, record_data)
            ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("notify.publish: other channels failed: %s", exc)
    outcome = _finish(item, results, decision, got)
    _announce_from_sync(item, alert="deck" in channels)
    return {"type": type_key, "feed_id": item.get("id"), "channels": results, "telegram": outcome}


async def publish(
    type_key: str,
    title: str,
    body: str = "",
    *,
    telegram: TelegramSender | None = None,
    telegram_async: Callable[[], Any] | None = None,
    defer_telegram: bool = False,
    priority: str = "normal",
    data: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    actions: list[dict[str, Any]] | None = None,
    source: str = "navig",
    dedupe: str | None = None,
) -> dict[str, Any]:
    """The async twin of :func:`publish_sync`, for producers inside the gateway.

    ``telegram_async`` is an awaitable-returning sender (the gateway channel's own
    ``send_message``); ``telegram`` a plain one. ``defer_telegram`` records and
    runs the other channels but leaves Telegram to the caller (a batch that sends
    several messages as one): the result then says ``telegram_deferred``. The SSE ``notification`` /
    ``feed_item`` event goes out here, so an open Feed updates live.
    """
    master_on, channels = _plan(type_key)
    record_data = _payload(data, media, links, actions)
    if not master_on:
        item = _record(type_key, title, body, priority=priority,
                       data={**record_data, "skipped": "master_off"}, alert=False, source=source,
                       dedupe=dedupe)
        await _announce(item, alert=False)
        return {"type": type_key, "feed_id": item.get("id"), "channels": [], "skipped": "master_off"}

    decision = _gate(type_key, title, body, priority, channels, record_data)
    channels = decision.channels
    got = send_receipts.Receipts()
    alert = "deck" in channels
    item = _record(type_key, title, body, priority=priority, data=record_data, alert=alert,
                   source=source, dedupe=dedupe)
    await _announce(item, alert=alert)
    results: list[dict[str, Any]] = []
    if alert:
        results.append({"channel": "deck", "ok": bool(item), "detail": item.get("id", "")})
    deferred = "telegram" in channels and defer_telegram
    if "telegram" in channels and not defer_telegram:
        with send_receipts.collect(got):
            if telegram_async is not None:
                try:
                    out = await telegram_async()
                    ok, detail = bool(out), ("sent" if out else "not delivered")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("notify.publish: telegram send failed: %s", exc)
                    ok, detail = False, str(exc)
            else:
                ok, detail = await asyncio.to_thread(_send_telegram, telegram)
        results.append({"channel": "telegram", "ok": ok, "detail": detail})
    others = [c for c in channels if c not in ("deck", "telegram")]
    if others:
        results.extend(await _send_others(type_key, title, body, priority, others, record_data))
    outcome = _finish(item, results, None if deferred else decision, got)
    return {"type": type_key, "feed_id": item.get("id"), "channels": results,
            "telegram_deferred": deferred, "telegram": outcome}


async def record_reply(
    type_key: str,
    title: str,
    body: str = "",
    *,
    data: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    actions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Keep a copy of a CONVERSATIONAL reply in the Feed — nothing is sent.

    A reply is NAVIG answering the operator inside a chat they started (the
    TikTok card for a link they pasted, "written to journal", a transcript): it
    must go back where the question came from, so no switch may stop it. What the
    Feed adds is the record — it is filed silently (read), since the operator is
    reading it in that chat right now. Never raises.
    """
    item = _record(type_key, title, body, priority="normal",
                   data=_payload(data, media, links, actions), alert=False, source="navig")
    await _announce(item, alert=False)
    return item


def telegram_wanted(type_key: str) -> bool:
    """Would a message of *type_key* go to Telegram right now? For a producer that
    must decide BEFORE building an expensive Telegram payload (a video upload)."""
    master_on, channels = _plan(type_key)
    if not master_on or "telegram" not in channels:
        return False
    from navig.notify import policy

    # A paused source must not pay for a payload nobody will get. The other rules need
    # the finished message, so they are applied when it is published.
    return policy.get(type_key)["paused_until"] is None


async def _announce(item: dict[str, Any], *, alert: bool) -> None:
    if not item:
        return
    try:
        from navig.notify.router import get_notification_router

        await get_notification_router()._announce(item, alert=alert)
    except Exception:  # noqa: BLE001
        logger.debug("feed SSE emit failed", exc_info=True)


def _announce_from_sync(item: dict[str, Any], *, alert: bool) -> None:
    """A sync producer running INSIDE the gateway (its loop on this thread) can
    still push the live event; a CLI / cron child has no gateway, and an open
    Feed picks the row up on its next poll."""
    if not item:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        from navig.core.background import spawn

        # spawn holds a strong reference: a bare create_task handle can be
        # garbage-collected before the event goes out.
        spawn(_announce(item, alert=alert), name="feed-announce")
    except Exception:  # noqa: BLE001
        pass
