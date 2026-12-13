"""``/testing`` must really open the campaign card, not merely be registered.

The command is a hand-written insertion into core (one registry entry plus one mixin
method) that the plugin supplies the screens for. A registry entry alone proves
nothing: if the handler raised, the operator would see silence in the bot while every
static check stayed green. This exercises the handler itself with the transport
replaced, and covers both worlds — the plugin installed, and a profile without it.
"""

from __future__ import annotations

import sys

import pytest

from navig.gateway.channels.telegram import TelegramChannel

OWNER = 12345


def _channel() -> TelegramChannel:
    channel = TelegramChannel.__new__(TelegramChannel)
    TelegramChannel.__init__(channel, bot_token="x", allowed_users=[OWNER])  # type: ignore[arg-type]
    return channel


@pytest.mark.asyncio
async def test_testing_opens_the_campaign_card(monkeypatch):
    from navig_distribution import testing_center

    from navig.telegram import cards as cards_module

    opened: list[tuple] = []

    async def fake_send_card(chat_id, screen, context, channel=None):
        opened.append((chat_id, screen.title, context.prefix, context.key))
        return {"message_id": 1}

    monkeypatch.setattr(cards_module, "send_card", fake_send_card)
    channel = _channel()
    await channel._handle_testing(OWNER, OWNER, "/testing")

    assert len(opened) == 1, "the command opened nothing in the chat"
    chat_id, title, prefix, key = opened[0]
    assert chat_id == OWNER
    assert title == "🧪 Testing centre"
    assert (prefix, key) == (testing_center.PREFIX, "root")


@pytest.mark.asyncio
async def test_without_the_plugin_the_command_says_so_instead_of_crashing(monkeypatch):
    sent: list[str] = []

    async def fake_send_message(chat_id, text, **kwargs):
        sent.append(text)
        return {"message_id": 2}

    # Simulate a profile with no navig-distribution: the import must fail honestly.
    monkeypatch.setitem(sys.modules, "navig_distribution", None)
    channel = _channel()
    monkeypatch.setattr(channel, "send_message", fake_send_message)
    await channel._handle_testing(OWNER, OWNER, "/testing")

    assert sent and "navig-distribution" in sent[0], sent
