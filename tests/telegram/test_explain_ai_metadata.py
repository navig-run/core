"""`/explain_ai` must call the gateway handler with its required `metadata` argument.

`create_telegram_channel()` (the path `daemon/telegram_worker.py` uses) installs
`handle_message(channel, user_id, message, metadata)`. The command omitted
`metadata`, so every call raised TypeError and answered "Couldn't generate".
"""

from __future__ import annotations

import asyncio

from navig.gateway.channels.telegram import create_telegram_channel
from navig.gateway.channels.telegram_commands import TelegramCommandsMixin


class _Router:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def route_message(self, **kw):
        self.calls.append(kw)
        return "Quantum computing uses qubits."


class _Gateway:
    def __init__(self) -> None:
        self.router = _Router()


def test_explain_ai_reaches_the_gateway_router():
    gw = _Gateway()
    ch = create_telegram_channel(gw, {"bot_token": "123:ABC"})
    assert ch is not None
    sent: list[str] = []

    async def _send(chat_id, text, parse_mode=None, **kw):
        sent.append(text)

    async def _typing(chat_id, *a, **kw):
        return None

    ch.send_message = _send
    ch.send_typing = _typing

    asyncio.run(
        TelegramCommandsMixin._handle_explain_ai(
            ch, chat_id=5, user_id=7, text="/explain_ai quantum computing"
        )
    )

    assert len(gw.router.calls) == 1
    assert gw.router.calls[0]["metadata"] == {}
    assert sent == ["Quantum computing uses qubits."]


def test_a_streamed_reply_reaches_the_gateway_router():
    """`_stream_reply` always passes `on_partial`; the worker's handler did not accept it."""
    gw = _Gateway()
    ch = create_telegram_channel(gw, {"bot_token": "123:ABC"})
    assert ch is not None

    async def _partial(_text):
        return None

    reply = asyncio.run(
        ch.on_message(channel="telegram", user_id="1", message="hi", metadata={}, on_partial=_partial)
    )
    assert reply == "Quantum computing uses qubits."
    assert gw.router.calls[0]["on_partial"] is _partial
