"""Keep the Feed and Telegram in step: read here is read there, deleted here is deleted there.

Three facts about Telegram shape this module:

* A bot may delete its own message for 48 hours (:func:`delete_copy` says so honestly
  instead of claiming a copy is gone).
* A bot is never told that the operator READ a message. Only the operator's own account
  knows, so the read sync runs through the MTProto login (``navig telegram login``) and
  is idle without one. Pressing a button on a message, or replying to it, is visible to
  the bot and marks the row read with no login at all (:func:`note_touched`).
* In a private chat the bot and the operator number the SAME message differently, so ids
  cannot be compared there. The server's timestamp is identical on both sides; that is
  what a private chat is matched on. Channels share their ids.

Telegram keeps one read position per chat, not one flag per message. Reading in the Feed
therefore moves that position only across messages the Feed knows AND has as read: it
stops at the first unread or unknown one, so nothing unseen is ever marked read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger("navig.notify.telegram_sync")

#: How far back a pass looks. Older unread rows are left to the operator.
WINDOW_DAYS = 30
#: Between passes while something unread has a Telegram copy.
INTERVAL_S = 60.0
#: Between passes when nothing is unread here (another process may have marked rows read).
IDLE_INTERVAL_S = 600.0
#: After a failed pass (flood wait, no network).
BACKOFF_S = 600.0
BOOT_DELAY_S = 45.0
_TICK_S = 3.0
#: A row recorded before ``sent_at`` existed carries only its own creation time, which is
#: earlier than the send. Leave this much room before calling such a row read.
_LEGACY_SLACK_S = 180
_DIALOGS = 100
_UNREAD_PAGE = 100

_kicked = False


def kick() -> None:
    """The operator read something in NAVIG OS: sync within seconds, not a minute."""
    global _kicked
    _kicked = True


# ── one row's Telegram copies ────────────────────────────────────────────────


def copies(item: dict[str, Any]) -> list[tuple[int, int]]:
    """``(chat_id, message_id)`` of every message this row became on Telegram."""
    rec = (item.get("data") or {}).get("_tg")
    if not isinstance(rec, dict):
        return []
    raw = rec.get("messages") if isinstance(rec.get("messages"), list) else [rec]
    out: list[tuple[int, int]] = []
    for m in raw:
        if isinstance(m, dict) and isinstance(m.get("chat_id"), int) and isinstance(m.get("message_id"), int):
            out.append((m["chat_id"], m["message_id"]))
    return out


def delete_copy(item: dict[str, Any]) -> str:
    """Delete the row's Telegram message(s). Returns what happened:

    ``none`` (it has no known copy) · ``deleted`` · ``too_old`` (past Telegram's 48 h) ·
    ``pending`` (an unanswered question: its buttons are still needed there) · ``failed``.
    """
    from navig.notify import telegram_routes
    from navig.telegram import chat_tidy

    found = copies(item)
    if not found:
        return "none"
    if chat_tidy._protected() & set(found):
        return "pending"
    worst = "deleted"
    for chat_id, message_id in found:
        try:
            res = telegram_routes._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except Exception as exc:  # noqa: BLE001 — the Feed row goes either way; report the copy
            logger.info("telegram copy not deleted: %s", type(exc).__name__)
            return "failed"
        why = str(res.get("description") or "").lower()
        if res.get("ok") or "not found" in why:
            continue
        if "can't be deleted" in why:
            worst = "too_old"
        else:
            logger.info("telegram copy not deleted: %s", why)
            return "failed"
    return worst


def edit_copy(item: dict[str, Any], html: str, *, keyboard: list[list[dict]] | None = None) -> bool:
    """Rewrite the row's Telegram message in place, without a sound.

    False when there is no single message to edit, or Telegram no longer has it.
    """
    from navig.messaging.notify_operator import truncate_for_telegram
    from navig.notify import telegram_routes

    found = copies(item)
    if len(found) != 1:
        return False
    chat_id, message_id = found[0]
    payload = {
        "chat_id": chat_id, "message_id": message_id, "text": truncate_for_telegram(html),
        "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
        "reply_markup": {"inline_keyboard": keyboard or []},
    }
    try:
        res = telegram_routes._call("editMessageText", payload)
    except Exception as exc:  # noqa: BLE001 — the caller sends a new message instead
        logger.info("telegram copy not edited: %s", type(exc).__name__)
        return False
    return bool(res.get("ok") or "not modified" in str(res.get("description") or "").lower())


async def note_touched(chat_id: Any, message_id: Any) -> None:
    """The operator pressed a button on this message or replied to it: they have read it."""
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return
    try:
        from navig.notify import feed

        changed = await asyncio.to_thread(feed.mark_read_by_message, chat_id, message_id)
        if changed:
            await _announce(changed)
    except Exception:  # noqa: BLE001 — bookkeeping must never cost the button its answer
        logger.debug("note_touched failed", exc_info=True)


async def _announce(ids: list[str]) -> None:
    """One silent event is enough: every open Feed and bell re-reads on it."""
    from navig.notify import feed
    from navig.notify.router import get_notification_router

    item = await asyncio.to_thread(feed.get, ids[0])
    if item:
        await get_notification_router()._announce(item, alert=False)


# ── the read sync ────────────────────────────────────────────────────────────


@dataclass
class ChatState:
    """One chat as the operator's own account sees it."""

    chat_id: int
    #: Private chats number messages per side; match them on time, not id.
    private: bool
    read_max_id: int
    #: Incoming messages past the read position, oldest first: ``(id, unix time)``.
    unread: list[tuple[int, int]] = field(default_factory=list)
    #: Already read there, but sent in the same second as the oldest unread message.
    read_same_second: int = 0


def _sent_at(row: dict[str, Any]) -> tuple[int, bool]:
    """``(unix time, exact)`` — Telegram's own stamp when the row has it."""
    at = (row["data"].get("_tg") or {}).get("sent_at")
    if isinstance(at, int):
        return at, True
    try:
        return int(datetime.fromisoformat(row["created_at"]).timestamp()), False
    except (TypeError, ValueError):
        return 2**62, False


def rows_read_there(rows: list[dict[str, Any]], chat: ChatState, *, asked_at: float) -> list[str]:
    """Ids of the unread rows the operator has already read in Telegram."""
    out: list[str] = []
    oldest_unread = chat.unread[0][1] if chat.unread else int(asked_at)
    for row in rows:
        if row["read"] or row["data"].get("_keep_unread"):
            continue
        mine = [m for c, m in copies(row) if c == chat.chat_id]
        if not mine:
            continue
        if not chat.private:
            if max(mine) <= chat.read_max_id:
                out.append(row["id"])
            continue
        at, exact = _sent_at(row)
        # Strictly before: two messages in the same second must not vouch for each other.
        if at + (0 if exact else _LEGACY_SLACK_S) < oldest_unread:
            out.append(row["id"])
    return out


def read_position(rows: list[dict[str, Any]], chat: ChatState) -> int | None:
    """The message id Telegram's read position may move to, or ``None`` to leave it."""
    by_key: dict[int, list[bool]] = {}
    for row in rows:
        rec = row["data"].get("_tg") or {}
        listed = rec.get("messages") if isinstance(rec.get("messages"), list) else [rec]
        for m in listed:
            if not isinstance(m, dict) or m.get("chat_id") != chat.chat_id:
                continue
            key = m.get("sent_at") if chat.private else m.get("message_id")
            if isinstance(key, int):
                by_key.setdefault(key, []).append(bool(row["read"]))
    target: int | None = None
    # Two messages in one second share a key; one known row cannot speak for both.
    seen: dict[int, int] = {}
    if chat.private and chat.unread:
        seen[chat.unread[0][1]] = chat.read_same_second
    for mid, at in chat.unread:
        key = at if chat.private else mid
        seen[key] = seen.get(key, 0) + 1
    for mid, at in chat.unread:
        known = by_key.get(at if chat.private else mid) or []
        if not known or not all(known) or len(known) < seen[at if chat.private else mid]:
            break
        target = mid
    return target


async def _chats(
    client: Any, wanted: set[int], bot_id: int, my_id: int
) -> list[tuple[ChatState, Any]]:
    out: list[tuple[ChatState, Any]] = []
    # The bot also writes to other people; only the rows sent to THIS account are in its chat.
    dm = my_id if my_id in wanted else None
    async for d in client.iter_dialogs(limit=_DIALOGS):
        private = d.id == bot_id
        if not (private and dm) and d.id not in wanted:
            continue
        if getattr(d.entity, "forum", False):
            continue  # a forum keeps a read position per topic, not one for the chat
        state = ChatState(dm if private else d.id, private, int(d.dialog.read_inbox_max_id or 0))
        if d.unread_count:
            async for m in client.iter_messages(
                d.entity, min_id=state.read_max_id, reverse=True, limit=_UNREAD_PAGE
            ):
                if not m.out:
                    state.unread.append((m.id, int(m.date.timestamp())))
        if private and state.unread and state.read_max_id:
            first = state.unread[0][1]
            async for m in client.iter_messages(
                d.entity, max_id=state.read_max_id + 1, limit=_UNREAD_PAGE
            ):
                if int(m.date.timestamp()) < first:
                    break
                state.read_same_second += not m.out
        out.append((state, d.entity))
    return out


async def sync_once(client: Any = None) -> dict[str, int]:
    """One pass, both directions. ``{"read_here": n, "read_there": chats}``."""
    from navig.notify import feed, telegram_routes
    from navig.telegram.user_client import UserClient

    if client is None:
        async with UserClient() as c:
            return await sync_once(c)

    asked_at = time.time()
    rows = await asyncio.to_thread(feed.telegram_rows, WINDOW_DAYS)
    wanted = {c for row in rows for c, _m in copies(row)}
    if not wanted:
        return {"read_here": 0, "read_there": 0}
    bot_id = int(telegram_routes._token().split(":", 1)[0])
    chats = await _chats(client, wanted, bot_id, int((await client.get_me()).id))

    ids = [i for state, _e in chats for i in rows_read_there(rows, state, asked_at=asked_at)]
    changed = await asyncio.to_thread(feed.mark_many_read, ids)
    if changed:
        await _announce(ids)

    moved = 0
    for state, entity in chats:
        # A group's members can see who read a message; the bot chat and a channel show nobody.
        if not (state.private or getattr(entity, "broadcast", False)):
            continue
        target = read_position(rows, state)
        if target is not None:
            await client.send_read_acknowledge(entity, max_id=target)
            moved += 1
    return {"read_here": changed, "read_there": moved}


def available() -> bool:
    """The operator's own Telegram account is logged in on this machine."""
    try:
        from navig.telegram import config

        return bool(config.is_logged_in())
    except Exception:  # noqa: BLE001
        return False


async def run_read_sync() -> None:
    """The monitor loop (``monitors.telegram_read_sync``)."""
    global _kicked
    from navig.notify import feed

    await asyncio.sleep(BOOT_DELAY_S)
    wait = 0.0
    while True:
        since = time.monotonic()
        while time.monotonic() - since < wait and not _kicked:
            await asyncio.sleep(_TICK_S)
        _kicked = False
        if not await asyncio.to_thread(available):
            wait = IDLE_INTERVAL_S
            continue
        try:
            done = await asyncio.wait_for(sync_once(), timeout=60)
            if any(done.values()):
                logger.info("telegram read sync: %s", done)
            busy = await asyncio.to_thread(feed.unread_count)
            wait = INTERVAL_S if busy else IDLE_INTERVAL_S
        except Exception as exc:  # noqa: BLE001 — one bad pass must not end the loop
            logger.warning("telegram read sync failed: %s", exc or type(exc).__name__)
            # Not even a kick may hurry the next try: a flood wait would only grow.
            await asyncio.sleep(BACKOFF_S)
            wait = 0.0
