"""Log a weight from NAVIG OS — the weigh-in without Telegram.

    POST /api/deck/health/weigh-in   {value, day?: YYYY-MM-DD}

The same rules as answering the Telegram prompt
(:func:`navig.telegram.body_actions.consume_reply`), because it writes the same
``metrics.csv``: the number is parsed by :func:`body_metrics.parse_weight` (87.4,
87,4, "87.4 kg"; out-of-range → 400), a jump far from the last reading must be
sent twice to count (409 the first time — ``body_metrics.confirm_value``, the
Telegram flow's own confirmation), and an outstanding Telegram prompt for that day
is taken and deleted so its reply box stops asking a question already answered.

The confirmation is filed in the Feed, like the Telegram "✅ Recorded" receipt.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None

logger = logging.getLogger(__name__)

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _ok(data: object) -> "web.Response":
    return web.json_response({"ok": True, "data": data})


def _err(msg: str, status: int = 400, **extra: Any) -> "web.Response":
    return web.json_response({"ok": False, "error": msg, **extra}, status=status)


def _operator_chat() -> int | None:
    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id

        raw = resolve_operator_chat_id()
        return int(raw) if raw else None
    except Exception:  # noqa: BLE001 — no chat is a normal state now
        return None


#: A surprising value waiting for its confirming second send: (value, when).
_CONFIRM_WINDOW_S = 600
_pending: dict[str, float] = {}


def _confirm_here(value: float) -> bool:
    """True when *value* repeats the one sent within the last few minutes; else
    remember it. A typo is rarely made twice identically."""
    import time

    now = time.time()
    for key, ts in list(_pending.items()):
        if now - ts > _CONFIRM_WINDOW_S:
            _pending.pop(key, None)
    key = f"{value:g}"
    if key in _pending:
        _pending.pop(key, None)
        return True
    _pending.clear()
    _pending[key] = now
    return False


def _log(value_raw: str, day: str) -> dict[str, Any]:
    """The blocking part: parse, confirm, write, settle. Raises ValueError /
    LookupError with the operator-facing text."""
    from navig.checkins.engine import weigh_path
    from navig.spaces import body_metrics as bm
    from navig.telegram import body_actions

    chat = _operator_chat()
    path = weigh_path(chat) if chat is not None else bm.default_path()
    try:
        value = bm.parse_weight(value_raw)
    except bm.WeightParseError as exc:
        raise ValueError(str(exc)) from exc
    last = bm.latest(path)
    if bm.is_implausible_jump(value, last[1] if last else None):
        # Same confirmation as Telegram: the identical value a second time counts.
        # Telegram keeps the pending value on its open prompt; logging from NAVIG OS
        # often has no prompt open, so the route remembers it for a few minutes.
        has_prompt = chat is not None and bm.pending_prompt(chat) is not None
        confirmed = bm.confirm_value(chat, value) if has_prompt else _confirm_here(value)
        if not confirmed:
            delta = abs(value - last[1]) if last else 0.0
            raise LookupError(body_actions.t("weigh.implausible", value=f"{value:g}", delta=f"{delta:.1f}"))
    bm.upsert(path, day, {"weight_kg": f"{value:g}"})
    prompt = bm.take_weigh_prompt(chat, day) if chat is not None else None
    return {
        "value": value,
        "day": day,
        "text": body_actions.settled_text(path, day, value),
        "prompt": prompt,
        "chat": chat,
    }


async def _dismiss_telegram_prompt(chat: int, message_id: int) -> None:
    """Delete the now-answered Telegram prompt (best-effort, never raises)."""
    try:
        from navig.telegram.api import _api_call, _load_telegram_token

        await asyncio.to_thread(
            _api_call, _load_telegram_token(), "deleteMessage",
            {"chat_id": chat, "message_id": message_id},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("weigh-in: could not delete the Telegram prompt: %s", exc)


async def handle_health_weigh_in(request: "web.Request") -> "web.Response":
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return _err("body must be a JSON object")
    raw = body.get("value")
    if raw is None or isinstance(raw, bool) or str(raw).strip() == "":
        return _err("value is required (a weight in kg, e.g. 87.4)")
    day = str(body.get("day") or date.today().isoformat())
    if not _DAY.match(day):
        return _err("day must be YYYY-MM-DD")
    try:
        result = await asyncio.to_thread(_log, str(raw), day)
    except ValueError as exc:
        return _err(str(exc), 400)
    except LookupError as exc:
        return _err(str(exc), 409, needs_confirm=True)
    except Exception as exc:  # noqa: BLE001
        logger.exception("weigh-in from NAVIG OS failed")
        return _err(f"not recorded: {exc}", 500)

    if result["prompt"] and result["chat"] is not None:
        await _dismiss_telegram_prompt(result["chat"], result["prompt"][1])
    try:
        from navig.notify.publish import plain_text, record_reply

        await record_reply("weigh_in", plain_text(result["text"]), links=[{"label": "Open Health", "app": "life"}])
    except Exception:  # noqa: BLE001 — the reading is on disk; the receipt is a bonus
        logger.debug("weigh-in receipt not filed", exc_info=True)
    return _ok({"value": result["value"], "day": result["day"], "text": result["text"]})
