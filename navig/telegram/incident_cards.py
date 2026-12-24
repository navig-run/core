"""The buttons on a host incident: View checks · Acknowledge · Snooze.

The card is drawn and edited by :mod:`navig.notify.incidents`; this module owns what a
press does. Callbacks carry the incident id only, so a press on an old card shows the
incident as it is now, never as it was when the card was sent.
"""

from __future__ import annotations

import logging
import time
from html import escape
from typing import Any

from navig.telegram.cards import encode, register_card_action

logger = logging.getLogger(__name__)

PREFIX = "inc"
#: A phone screen of checks; the Feed row has the rest.
MAX_ROWS = 25


def _t(key: str, **fields: Any) -> str:
    from navig.core import i18n

    return i18n.t(f"tg.incident.{key}", **fields)


def _button(label: str, action: str, ident: str) -> dict[str, str]:
    return {"text": label, "callback_data": encode(PREFIX, action, ident)}


def keyboard(inc: dict[str, Any], *, now: float | None = None) -> list[list[dict[str, str]]]:
    """Only what can be done now: a recovered incident has nothing left to press."""
    if inc["state"] != "firing":
        return []
    ident = inc["id"]
    row = [_button(_t("btn_view"), "view", ident)]
    if not inc["acknowledged_at"]:
        row.append(_button(_t("btn_ack"), "ack", ident))
    snoozed = (inc["snoozed_until"] or 0) > (time.time() if now is None else now)
    row.append(_button(_t("btn_unsnooze"), "wake", ident) if snoozed else _button(_t("btn_snooze"), "snz", ident))
    return [row]


def detail_html(inc: dict[str, Any]) -> str:
    from navig.notify import incidents

    now = time.time()
    lines = [f"<b>{escape(incidents.headline(inc))}</b>", ""]
    ordered = sorted(inc["checks"], key=lambda c: (c["state"] != "failing", c["since"]))
    for c in ordered[:MAX_ROWS]:
        mark = "✗" if c["state"] == "failing" else "✓"
        if c["state"] != "failing":
            what = _t("state_ok")
        elif c["kind"] == "restarting":
            what = _t("state_restarting", n=c["detail"] or "?")
        else:
            what = c["detail"] or _t("state_failed")
        when = incidents._clock(c["since"], now)
        lines.append(f"{mark} <b>{escape(c['name'])}</b> — {escape(what)} · {when}")
    if len(ordered) > MAX_ROWS:
        lines.append(_t("more", n=len(ordered) - MAX_ROWS))
    lines += ["", _t("last_report", time=incidents._clock(inc["last_seen_at"], now))]
    return "\n".join(lines)


async def _draw(action: Any, html: str, rows: list) -> None:
    """Edit as HTML: the framework's own edit is plain text and would drop the bold."""
    if action.chat_id is None or action.message_id is None:
        return
    from navig.telegram.cards import _api

    payload = {
        "chat_id": action.chat_id, "message_id": action.message_id, "text": html,
        "parse_mode": "HTML", "reply_markup": {"inline_keyboard": rows},
    }
    try:
        await _api(action.channel, "editMessageText", payload)
    except Exception:  # noqa: BLE001 — "not modified" or a deleted card; the press is recorded
        logger.debug("incident card redraw failed", exc_info=True)


async def handle(action: Any) -> None:
    from navig.notify import incidents

    ident = (action.key or "").strip()
    if action.action == "close":
        incidents.forget_message(ident)
        return None
    if action.action == "ack":
        inc = incidents.acknowledge(ident)
    elif action.action == "snz":
        inc = incidents.snooze(ident, minutes=60)
    elif action.action == "wake":
        inc = incidents.snooze(ident, minutes=0)
    else:
        inc = incidents.get(ident)
    if inc is None:
        await _draw(action, escape(_t("gone")), [])
        return None
    if action.action == "view":
        nav = [[_button(_t("btn_refresh"), "view", ident), _button(_t("btn_back"), "back", ident)]]
        await _draw(action, detail_html(inc), nav + keyboard_actions(inc))
        return None
    await _draw(action, incidents._html(inc), keyboard(inc))
    return None


def keyboard_actions(inc: dict[str, Any]) -> list[list[dict[str, str]]]:
    """The same actions without the View button (it is the screen already open)."""
    rows = keyboard(inc)
    return [rows[0][1:]] if rows and len(rows[0]) > 1 else []


def _toast(action_name: str) -> str:
    key = {"ack": "toast_ack", "snz": "toast_snooze", "wake": "toast_wake"}.get(action_name)
    return _t(key) if key else ""


def register() -> None:
    register_card_action(PREFIX, handle, ack=_toast, on_close=handle)


# Registered on import by every process that can receive a press (navig.gateway.notifications).
register()
