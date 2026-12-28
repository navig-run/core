"""The card for a last click: what a goal's browser stopped at, with Approve and Decline.

A goal fills in a website's form and stops before the button that pays, orders, sends,
publishes, deletes or submits (``navig.missions.web_actions``). The operator sees the site,
the button, the amount, every value and a picture of the page, and decides here. Approve
lets exactly that click happen once and starts a cycle to do it; nothing else is implied.
"""

from __future__ import annotations

import logging
from typing import Any

from navig.telegram.cards import (
    SUMMARY,
    Action,
    CardButton,
    Context,
    Screen,
    register_card_action,
    render,
    result_screen,
)

logger = logging.getLogger(__name__)

PREFIX = "web"
#: A phone screen of values, each long enough to judge. What is cut says so.
MAX_FIELDS = 14
FIELD_CHARS = 700
VALUES_CHARS = 2600


def _t(key: str, **fields: Any) -> str:
    from navig.core import i18n

    return i18n.t(key, **fields)


def _title(row: dict[str, Any]) -> str:
    return _t(f"web.title.{row.get('kind')}")


def _values(row: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    used = 0
    fields = list(row.get("fields") or [])
    for index, (name, value) in enumerate(fields):
        text = " ".join(str(value).split()) if len(str(value)) < 80 else str(value).strip()
        if len(text) > FIELD_CHARS:
            # The end of a long message matters as much as its start.
            text = f"{text[: FIELD_CHARS - 200]} […] {text[-180:]}"
        line = f"• {name}: {text}"
        if index >= MAX_FIELDS or used + len(line) > VALUES_CHARS:
            lines.append(_t("web.more", n=len(fields) - index))
            break
        used += len(line)
        lines.append(line)
    return lines


def screen(row: dict[str, Any], goal_title: str) -> Screen:
    facts = [_t("web.site", site=row.get("site")), _t("web.button", label=row.get("label"))]
    if row.get("amount"):
        facts.append(_t("web.amount", amount=row["amount"]))
    if goal_title:
        facts.append(_t("web.goal", title=goal_title))
    parts = ["\n".join(facts)]
    values = _values(row)
    if values:
        parts.append("\n".join([_t("web.values"), *values]))
    parts.append(_t("web.explain"))
    url = str(row.get("url") or "")
    page = ((CardButton(_t("web.open"), url=url),),) if url.startswith(("https://", "http://")) else ()
    return Screen(
        title=_title(row),
        body="\n\n".join(parts),
        kind=SUMMARY,
        rows=((CardButton(_t("web.approve"), action="yes"), CardButton(_t("web.decline"), action="no")), *page),
    )


async def _send_picture(gateway: Any, row: dict[str, Any], caption: str) -> None:
    """The page as the operator would have seen it. The card stands without it."""
    channel = getattr(gateway, "channels", {}).get("telegram") if gateway is not None else None
    if channel is None or not row.get("screenshot"):
        return
    try:
        from html import escape

        from navig.missions import goal_workspace, standing_goals

        picture = goal_workspace.resolve_inside(
            goal_workspace.goal_dir(str(row.get("goal_id"))), str(row["screenshot"])
        )
        chat = standing_goals._picture_chat("approval")
        if picture is not None and picture.is_file() and chat:
            await channel.send_photo(int(chat), picture.read_bytes(), caption=escape(caption))
    except Exception:  # noqa: BLE001
        logger.warning("web card %s: the picture was not sent", row.get("id"), exc_info=True)


async def send_waiting(gateway: Any, goal: dict[str, Any]) -> int:
    """Send a card for each last click *goal* is waiting on and has not asked about yet."""
    from navig.missions import web_actions
    from navig.notify.router import dispatch

    sent = 0
    for row in web_actions.uncarded(str(goal.get("id"))):
        shown = screen(row, str(goal.get("title") or ""))
        _text, keyboard = render(shown, Context(PREFIX, row["id"]))
        await _send_picture(gateway, row, _t("web.caption", title=shown.title))
        result = await dispatch(
            "approval", shown.title, shown.body, priority="high",
            data={"source": "navig", "goal_id": goal.get("id"), "web_action": row["id"], "tidy": False},
            keyboard=keyboard, dedupe_key=f"web:{row['id']}",
        )
        outcome = str(((result or {}).get("telegram") or {}).get("outcome") or "")
        if outcome in ("failed", "suppressed"):
            # The buttons live in Telegram: a card that did not arrive has asked nobody.
            logger.warning("web card %s did not reach the operator (%s); it is sent again next cycle", row["id"], outcome)
            continue
        web_actions.mark_carded(row["id"])
        sent += 1
    return sent


def _start(goal_id: str, action: Action) -> bool:
    """Let the goal finish it now. False when a cycle is running or it cannot run."""
    from navig.missions import standing_goals as sg
    from navig.store.board import get_board_store
    from navig.telegram import goal_cards

    store = get_board_store()
    goal = store.get_goal(goal_id)
    if goal is None:
        return False
    if goal.get("run_state") == "paused":
        goal = sg.resume_goal(goal_id, store=store)[0] or goal
    if goal.get("run_state") != "active" or sg.cycle_running(goal):
        return False
    goal_cards._start_cycle(goal, Action(PREFIX, action.action, action.key))
    return True


async def handle(action: Action) -> Screen | None:
    """One ``cd:web:yes|no:<id>`` press."""
    from navig.missions import web_actions

    if action.action not in ("yes", "no"):
        row = web_actions.get(action.key)
        return screen(row, "") if row and row.get("state") == web_actions.PENDING else None
    row, _why = web_actions.decide(action.key, action.action == "yes")
    if row is None:
        return result_screen(_t("web.gone"))
    what = web_actions.one_line(row)
    if action.action == "no":
        return result_screen(_t("web.declined"), what)
    started = _start(str(row.get("goal_id")), action)
    return result_screen(_t("web.approved") if started else _t("web.approved_later"), what)


def _ack(name: str) -> str:
    return _t("web.toast.approve") if name == "yes" else _t("web.toast.decline") if name == "no" else ""


def register() -> None:
    """Register the ``web`` prefix. Idempotent — re-registering replaces the handler."""
    register_card_action(PREFIX, handle, ack=_ack)


register()

__all__ = ["PREFIX", "handle", "register", "screen", "send_waiting"]
