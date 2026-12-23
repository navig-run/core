"""Inbound Signals ingest: POST /api/ingest/{source}

Your own website/backend fires HMAC-signed events here; each verified event is
mapped onto a notification type and handed to ``notify.dispatch``, so it lands in
the deck (bell + Inbox + toast) and every channel you enabled for that type in
Settings → Notifications.

Self-authenticating: no deck/Bearer auth sits on ``/api/*`` (only ``/api/deck/*``
is gated), so this route validates the per-source HMAC itself — exactly like the
SMS/Telegram webhook routes do for their providers.

Reachability without a tunnel is Lighthouse: the edge forwards the opaque public
path ``/ingest/<tenant>/<source>`` down the uplink, which rewrites it to this
loopback route. See ``navig/cloud/uplink.py``.
"""

from __future__ import annotations

import collections
import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiohttp import web

    from navig.gateway.server import NavigGateway  # noqa: F401

try:
    from aiohttp import web
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("aiohttp is required for gateway routes") from exc

logger = logging.getLogger("navig.notify")

_MAX_BODY = 256 * 1024  # 256 KB — signal payloads are small JSON
# Replay-dedupe within the timestamp window: (source, signature) -> first-seen
# monotonic time. Eviction is by AGE (primary), not count: a signature older than
# the replay window can never gate a valid replay (verify_and_render rejects an
# out-of-tolerance timestamp), so we drop it. The count cap is only a memory
# backstop under a flood — the old count-only cap (2000) evicted in-window sigs
# early under sustained load, silently reopening the replay hole.
_SEEN: "collections.OrderedDict[str, float]" = collections.OrderedDict()
# 2x the verify tolerance (signals.DEFAULT_TOLERANCE_S = 300) — comfortably covers
# the whole window in either clock-skew direction.
_SEEN_TTL_S = 600.0
_SEEN_CAP = 20000  # memory backstop only (time eviction keeps it far smaller normally)


def register(app: "web.Application", gateway: "NavigGateway") -> None:
    """Register the ingest route (public — your websites POST here, signed)."""
    app.router.add_post("/api/ingest/{source}", _handler)


def _seen(key: str, *, now: float | None = None) -> bool:
    """Return True if *key* was seen within the replay window (and record it if not).

    Entries are kept in first-seen order and evicted by AGE once past
    ``_SEEN_TTL_S`` — so the window can't be reopened by evicting an in-window
    signature early under load. A replay-hit does NOT refresh the age (the window
    is anchored to the original event's timestamp, not the replay's arrival).
    """
    now = time.monotonic() if now is None else now
    cutoff = now - _SEEN_TTL_S
    # Drop expired entries from the front (oldest first-seen); stop at the first
    # still-fresh one since insertion order == first-seen order.
    while _SEEN:
        oldest = next(iter(_SEEN))
        if _SEEN[oldest] >= cutoff:
            break
        del _SEEN[oldest]
    if key in _SEEN:
        return True
    _SEEN[key] = now
    # Memory backstop: only trips under a flood of unique sigs within one window.
    while len(_SEEN) > _SEEN_CAP:
        _SEEN.popitem(last=False)
    return False


async def _handler(request: "web.Request") -> "web.Response":
    from navig.notify import signals

    source_name = request.match_info.get("source", "")
    src = signals.get_source(source_name)
    if src is None or not src.get("enabled", True):
        return web.json_response({"ok": False, "error": "unknown_source"}, status=404)

    body = await request.read()
    if len(body) > _MAX_BODY:
        return web.json_response({"ok": False, "error": "payload_too_large"}, status=413)

    result = signals.verify_and_render(src, dict(request.headers), body)
    if not result.ok:
        return web.json_response(
            {"ok": False, "error": result.error}, status=result.http_status
        )

    # A verified provider event we don't announce (an unticked Stripe type, an
    # unpaid async checkout): ack 200 so the provider doesn't retry it for days.
    if result.ignored:
        return web.json_response(
            {"ok": True, "ignored": (result.data or {}).get("event_type") or True}
        )

    # Replay defence #2: drop a re-fired identical event.
    # (Marked BEFORE dispatch so a concurrent duplicate is caught; rolled back
    # below on any failure so a retry of a FAILED delivery isn't lost as a dupe.)
    # Provider events dedupe on the provider's own event id, DURABLY — Stripe
    # re-signs every retry (a new signature each time) and retries for days,
    # past both the in-memory window and any daemon restart.
    if result.event_id:
        if not signals.claim_event(source_name, result.event_id):
            return web.json_response({"ok": True, "duplicate": True})
        # One payment can arrive as two event types (a Checkout session completes
        # AND its PaymentIntent succeeds). Claim the payment too, so an endpoint
        # ticking both announces it once. The event id stays claimed either way,
        # so Stripe's retries of the losing event dedupe as well.
        payment_key = str((result.data or {}).get("payment_key") or "")
        pay_claim = f"pay:{payment_key}" if payment_key else ""
        if pay_claim and not signals.claim_event(source_name, pay_claim):
            # This event's payment is announced by its sibling: settle the event
            # id for good, or it would turn reclaimable when its lease runs out.
            signals.mark_delivered(source_name, result.event_id)
            return web.json_response({"ok": True, "duplicate": True})

        def _unmark() -> None:
            signals.release_event(source_name, result.event_id)
            if pay_claim:
                signals.release_event(source_name, pay_claim)

        # The claims are PENDING until this runs: a daemon that dies mid-delivery
        # leaves them to expire, so the provider's retry is delivered, not acked
        # as a duplicate.
        def _settle() -> None:
            signals.mark_delivered(source_name, result.event_id)
            if pay_claim:
                signals.mark_delivered(source_name, pay_claim)
    else:
        replay_key = f"{source_name}:{result.signature}"
        if _seen(replay_key):
            return web.json_response({"ok": True, "duplicate": True})

        def _unmark() -> None:
            _SEEN.pop(replay_key, None)

        def _settle() -> None:
            pass  # the in-memory replay mark is already final

    # A source a plugin claimed for an ACTION (e.g. a voice assistant driving
    # OBS) runs it instead of ringing. Same checks above; only the sink differs.
    from navig.gateway import ingest_actions

    action = ingest_actions.get(source_name)
    if action is not None:
        try:
            reply = await action(dict((result.data or {}).get("payload") or {}))
        except Exception:  # noqa: BLE001 — the action failed; let a retry re-attempt
            _unmark()
            logger.warning("signal '%s': action failed", source_name, exc_info=True)
            return web.json_response({"ok": False, "error": "action_failed"}, status=502)
        _settle()
        signals.record_hit(source_name)
        return web.json_response({"ok": True, **(reply or {})})

    try:
        from navig.notify import dispatch as notify_dispatch

        # The provider's own event id is the identity of this arrival: two real
        # $19.99 payments are two arrivals, while five taps on a test button (no
        # identity) still collapse on their identical words. A mail arrival carries its
        # Message-ID: two mails that render alike stay two entries.
        dedupe_key = f"{source_name}:{result.event_id}" if result.event_id else None
        message_id = ((result.data or {}).get("payload") or {}).get("message_id")
        if dedupe_key is None and isinstance(message_id, str) and message_id:
            dedupe_key = f"{source_name}:{message_id}:{result.title}"

        outcome = await notify_dispatch(
            result.notify_type,
            result.title,
            result.body,
            priority=result.priority,
            data=result.data,
            dedupe_key=dedupe_key,
        )
    except Exception:  # noqa: BLE001 — dispatch blew up before delivering anything
        _unmark()  # not delivered → let a retry re-attempt
        logger.debug("signal dispatch failed for %s", source_name, exc_info=True)
        return web.json_response({"ok": False, "error": "dispatch_failed"}, status=502)

    channels = [c.get("channel") for c in (outcome.get("channels") or []) if c.get("ok")]
    # A delivery was ATTEMPTED to ≥1 channel and every one FAILED — a real failure,
    # not an intentional mute (master-off / muted / no enabled channels yield an
    # EMPTY channel list, which is an honest 200). Don't ack success and swallow the
    # replay dedupe: roll the mark back and return a retryable 502 so the signed
    # sender re-fires instead of silently losing the event.
    if (outcome.get("channels") or []) and not channels:
        _unmark()
        logger.warning("signal '%s': every channel failed to deliver", source_name)
        return web.json_response(
            {"ok": False, "error": "delivery_failed"}, status=502
        )

    _settle()
    signals.record_hit(source_name)  # best-effort (guarded; never raises)
    return web.json_response(
        {"ok": True, "type": result.notify_type, "delivered": channels}
    )
