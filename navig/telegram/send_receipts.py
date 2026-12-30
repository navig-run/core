"""What Telegram actually answered to the sends made inside a block.

The notify layer used to learn one bit about a Telegram send ("ok"). Editing a card
later needs the message id and the chat it really landed in (a refused route falls back
to the DM), and an honest delivery record needs to tell "Telegram refused it" from
"we never got an answer". Every send path already passes its result through
``chat_tidy.note``; that is where :func:`note` is called from::

    with receipts.collect() as got:
        deliver(...)
    got.messages  # [{"chat_id": …, "message_id": …, "thread_id": …, "date": …}]
    got.unknown   # True when a request timed out after it was sent

The collector travels in a context variable, and ``asyncio.to_thread`` copies the
context, so a send made in a worker thread reports to the block that started it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Receipts:
    messages: list[dict[str, Any]] = field(default_factory=list)
    unknown: bool = False
    #: The last send went somewhere other than the type's own chat.
    fallback: bool = False

    @property
    def last(self) -> dict[str, Any] | None:
        return self.messages[-1] if self.messages else None


_CURRENT: ContextVar[Receipts | None] = ContextVar("navig_telegram_receipts", default=None)


@contextlib.contextmanager
def collect(into: Receipts | None = None) -> Iterator[Receipts]:
    """Gather receipts; *into* continues an existing collection. An inner block also
    reports to the one around it, so a caller of a caller still learns the message id."""
    outer = _CURRENT.get()
    box = into if into is not None else Receipts()
    before = len(box.messages)
    token = _CURRENT.set(box)
    try:
        yield box
    finally:
        _CURRENT.reset(token)
        if outer is not None and outer is not box:
            outer.messages.extend(box.messages[before:])
            outer.unknown = outer.unknown or box.unknown
            outer.fallback = outer.fallback or box.fallback


def note(message: Any) -> None:
    """Record one accepted Bot API message. Never raises; a no-op outside a block."""
    box = _CURRENT.get()
    if box is None or not isinstance(message, dict) or not message.get("message_id"):
        return
    chat = message.get("chat") or {}
    box.messages.append(
        {
            "chat_id": chat.get("id"),
            "message_id": message["message_id"],
            "thread_id": message.get("message_thread_id"),
            # The server's own stamp: the one thing the bot's copy of a private message and
            # the operator's have in common (navig.notify.telegram_sync).
            "date": message.get("date"),
        }
    )


def note_failure(exc: BaseException) -> None:
    """A send that raised: a read timeout means Telegram may well have delivered it."""
    box = _CURRENT.get()
    if box is not None and _ambiguous(exc):
        box.unknown = True


def note_fallback() -> None:
    box = _CURRENT.get()
    if box is not None:
        box.fallback = True


def _ambiguous(exc: BaseException) -> bool:
    # By name: `requests` is imported lazily by the senders, and a connect timeout
    # (nothing was sent) must not count.
    names = {c.__name__ for c in type(exc).__mro__}
    return "ReadTimeout" in names or (
        "TimeoutError" in names and "ConnectTimeout" not in names
    )
