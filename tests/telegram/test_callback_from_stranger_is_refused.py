"""A press from someone the bot does not serve must never reach a card handler.

Lives next to the campaign work because the approval cards are the reason it matters:
a ``cd:`` payload carries "send this message", and the only thing between a stranger's
tap and the handler is the channel's own authorisation gate. Asserted by BEHAVIOUR --
the real ``cards.dispatch`` is spied, the update is a plain dict -- because the failure
mode (the guard moved below the dispatch) is invisible to a reader and total in effect.

The third test is the control: it proves the spy really sits on the path, so the first
test cannot pass for the wrong reason.
"""

from __future__ import annotations

import pytest

from navig.gateway.channels.telegram import TelegramChannel

OWNER = 12345
STRANGER = 99999


def _channel(**kwargs: object) -> TelegramChannel:
    channel = TelegramChannel.__new__(TelegramChannel)
    TelegramChannel.__init__(channel, bot_token="x", **kwargs)  # type: ignore[arg-type]
    return channel


def _press(user_id: int, chat_id: int, data: str = "cd:tc:open:root") -> dict:
    return {
        "update_id": 1,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": user_id, "is_bot": False, "first_name": "x"},
            "message": {"message_id": 5, "chat": {"id": chat_id, "type": "private"}},
            "data": data,
        },
    }


def _spy(monkeypatch) -> list[str]:
    """Watch the object the channel actually calls: ``navig.telegram.cards.dispatch``."""
    from navig.telegram import cards as cards_module

    seen: list[str] = []

    async def fake_dispatch(channel, callback_query, callback_data):
        seen.append(callback_data)
        return True

    monkeypatch.setattr(cards_module, "dispatch", fake_dispatch)
    return seen


@pytest.mark.asyncio
async def test_a_strangers_press_never_reaches_the_card_dispatcher(monkeypatch):
    channel = _channel(allowed_users=[OWNER])
    seen = _spy(monkeypatch)
    await channel._process_update(_press(STRANGER, STRANGER))
    assert seen == [], "an unauthorised press reached the card dispatcher"


@pytest.mark.asyncio
async def test_the_owner_press_does_reach_it(monkeypatch):
    """The control: if this fails the first test proves nothing."""
    channel = _channel(allowed_users=[OWNER])
    seen = _spy(monkeypatch)
    await channel._process_update(_press(OWNER, OWNER))
    assert seen == ["cd:tc:open:root"], "the spy does not sit on the real path"
