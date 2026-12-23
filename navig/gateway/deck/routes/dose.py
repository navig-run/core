"""Answer a medication check-in from NAVIG OS — the dose card without Telegram.

    POST /api/deck/health/dose   {item, day, slot?, chat?, status: "taken" | "skipped"}

``slot`` is ``HHMM`` (``08:00`` is accepted) and may be omitted when the
medication has exactly one. ``chat`` is the chat the check-in was asked in (the
Feed card carries it); without it the operator chat is used.

The same record and the same rules as tapping the Telegram card
(``navig.checkins.engine._pill_tap``): the answer goes through
``engine._record_dose`` (one dose row, open prompts closed, the Telegram cards
settled), and the double-dose guard holds — a dose already taken is never
recorded a second time from here (409, saying when it was taken), and an already
taken dose cannot be turned into "skipped".
"""

from __future__ import annotations

import logging
import re
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None

logger = logging.getLogger(__name__)

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATUSES = ("taken", "skipped")


def _err(msg: str, status: int = 400) -> "web.Response":
    return web.json_response({"ok": False, "error": msg}, status=status)


def _operator_chat() -> int:
    """The chat the check-ins are scheduled for (records are kept per chat)."""
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id

        raw = resolve_operator_chat_id()
        return int(raw) if raw else 0
    except Exception:  # noqa: BLE001
        return 0


def _sender():
    """Settle the Telegram cards when a bot is set up; otherwise send nothing."""
    try:
        from navig.telegram.api import _load_telegram_token

        if _load_telegram_token():
            from navig.checkins.engine import http_sender

            return http_sender()
    except Exception:  # noqa: BLE001 — no bot is a normal state
        pass

    async def _nothing(_method: str, _payload: dict[str, Any]) -> Any:
        return None

    return _nothing


async def handle_health_dose(request: "web.Request") -> "web.Response":
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return _err("body must be a JSON object")
    status = str(body.get("status") or "")
    if status not in STATUSES:
        return _err("status must be taken or skipped")
    day = str(body.get("day") or "")
    if not _DAY.match(day):
        return _err("day must be YYYY-MM-DD")
    slot = body.get("slot")
    slot = str(slot) if slot not in (None, "") else None
    chat = body.get("chat")
    if chat is not None:
        try:
            chat = int(chat)
        except (TypeError, ValueError):
            return _err("chat must be a number")

    from navig.checkins import defs as d
    from navig.checkins import engine, records

    item = d.get_item(str(body.get("item") or ""))
    if item is None or item.kind != d.KIND_DOSE:
        return _err("no such medication check-in", 404)

    # Records compare slots by exact equality: anything but the item's own HHMM
    # would file a dose that closes nothing and hides from the double-dose guard.
    slots = item.slots()
    if slot is None:
        if len(slots) != 1:
            return _err(f"slot is required: one of {', '.join(slots)}")
        slot = slots[0]
    elif ":" in slot:
        hours, _, minutes = slot.partition(":")
        slot = f"{hours.zfill(2)}{minutes}"
    if slot not in slots:
        return _err(f"no {slot} dose for this medication: one of {', '.join(slots)}")

    chat = chat or _operator_chat()
    tz = engine._tz()
    rows = records.read(records.records_path(chat))
    taken = records.taken(rows, item.id, day, slot)
    if taken:
        # The double-dose guard: from here there is no "yes, a second one" step.
        first = engine._local_hhmm(taken[0].get("at") or taken[0].get("ts"), tz)
        return _err(f"already taken{f' at {first}' if first else ''} — a second dose is not recorded from here", 409)

    now = engine._now(tz)
    settled = await engine._record_dose(
        _sender(), chat, item, day, slot,
        records.TAKEN if status == "taken" else records.SKIPPED,
        at=now, source="navig-os", tz=tz,
    )
    try:
        from navig.notify.publish import plain_text, record_reply

        await record_reply("medication", plain_text(settled) or f"{item.name}: {status}")
    except Exception:  # noqa: BLE001 — the dose is recorded; the receipt is a bonus
        logger.debug("dose receipt not filed", exc_info=True)
    return web.json_response({"ok": True, "data": {"item": item.id, "day": day, "slot": slot, "status": status}})
