"""A live search by numeric chat id works in a session that has not met the chat yet."""

from __future__ import annotations

from types import SimpleNamespace

from navig.telegram import search


class _Client:
    """Like Telethon: a bare id resolves only after the chat list was read."""

    def __init__(self):
        self.warm = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get_dialogs(self):
        self.warm = True

    async def get_entity(self, target):
        if not self.warm:
            raise ValueError("Could not find the input entity for PeerUser(user_id=42)")
        return SimpleNamespace(id=target)

    async def iter_messages(self, entity, search, limit):
        yield SimpleNamespace(id=9, date="", sender_id=1, message=f"found {search}")


async def test_a_chat_id_is_found_after_reading_the_chat_list(monkeypatch):
    monkeypatch.setattr("navig.telegram.user_client.UserClient", _Client)
    (row,) = await search.search_live(42, "word", limit=5)
    assert (row["chat_id"], row["message_id"], row["text"]) == (42, 9, "found word")
