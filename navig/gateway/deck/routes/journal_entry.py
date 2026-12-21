"""Write today's journal from NAVIG OS — the evening entry without Telegram.

    POST /api/deck/journal   {text, day?: YYYY-MM-DD}

The same file and the same rules as answering the evening card's journal prompt
in Telegram (``_handle_pending_journal_input``): the entry goes into
``<space>/journal/<day>.md`` through :func:`navig.spaces.journal.append_entry`
(an identical re-send writes nothing twice), it is filed in the Feed, and — when
``journal.reflect`` is on — the same read-back is written and filed too.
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
#: An entry longer than this is almost certainly a paste gone wrong.
MAX_ENTRY_CHARS = 20_000


def _err(msg: str, status: int = 400) -> "web.Response":
    return web.json_response({"ok": False, "error": msg}, status=status)


def _tracker():
    """The tracker the operator's evening card writes into (so both surfaces fill
    the same journal), else the active space's."""
    from navig.spaces import habit_tracker

    try:
        from navig.messaging.notify_operator import resolve_operator_chat_id

        chat = resolve_operator_chat_id()
        if chat:
            return habit_tracker.resolve_target(int(chat))
    except Exception:  # noqa: BLE001 — no chat is a normal state
        pass
    return habit_tracker.tracker_path()


async def _reflect(entry: str) -> str | None:
    """The day's read-back, when the operator turned it on — the Telegram hook's
    exact call (`ai_actions.run_text_action("reflect", …)`)."""
    from navig.spaces import journal_reflection

    if not journal_reflection.is_enabled() or len(entry.strip()) < 40:
        return None
    from navig.telegram import ai_actions

    res = await ai_actions.run_text_action(
        "reflect",
        entry,
        is_owner=True,
        max_chars=journal_reflection.DAY_MAX_CHARS,
        mode=journal_reflection.DEFAULT_MODE,
        model_override=journal_reflection.model_override(),
    )
    return (res.get("result") or "").strip() if res.get("ok") else None


async def handle_journal_write(request: "web.Request") -> "web.Response":
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return _err("body must be a JSON object")
    text = body.get("text") if isinstance(body.get("text"), str) else body.get("value")
    if not isinstance(text, str) or not text.strip():
        return _err("text is required")
    if len(text) > MAX_ENTRY_CHARS:
        return _err(f"an entry is at most {MAX_ENTRY_CHARS} characters")
    day = str(body.get("day") or date.today().isoformat())
    if not _DAY.match(day):
        return _err("day must be YYYY-MM-DD")

    from navig.spaces import journal

    try:
        tracker = await asyncio.to_thread(_tracker)
        path, written = await asyncio.to_thread(journal.append_entry, tracker, day, text)
    except OSError as exc:
        logger.warning("journal write from NAVIG OS failed: %s", exc)
        return _err("could not write the journal file", 500)

    from navig.notify.publish import record_reply

    await record_reply("journal_saved", f"📓 {day}", text)
    reflecting = False
    if written:
        # The read-back is an LLM call (up to a minute) and NAVIG OS aborts a request
        # after 15 s: awaiting it here reported an already-saved entry as a failure.
        # Answer now; the reflection is filed in the Feed when it is ready.
        from navig.core.background import spawn

        spawn(_reflect_and_file(text), name="journal-reflect")
        reflecting = True
    data: dict[str, Any] = {
        "day": day,
        "file": f"journal/{path.name}",
        "written": written,
        "reflecting": reflecting,
    }
    return web.json_response({"ok": True, "data": data})


async def _reflect_and_file(entry: str) -> None:
    """The day's read-back, filed in the Feed when (and if) it comes. Never raises."""
    try:
        reflection = await _reflect(entry)
    except Exception as exc:  # noqa: BLE001 — the entry is saved; the read-back is a bonus
        logger.warning("journal reflection from NAVIG OS failed: %s", exc)
        return
    if not reflection:
        return
    from navig.notify.publish import plain_text, record_reply
    from navig.telegram.habit_actions import _t

    await record_reply("journal_reflection", _t("habit.journal.reflect.heading"), plain_text(reflection))
