"""Regression tests for the Phase-2 honesty gaps (2026-10-20 incident batch).

Five confirmed defects from the Telegram Business timing audit, each a place
where work happened — or failed — without leaving a usable trace:

1. Deck room posts into business chats sent with NO ``business_connection_id``
   (rejected or diverted) and logged nothing on success — the 12:06:38
   as-owner post had no server-side record of its origin.
2. The worker's top-level crash traceback died on uncaptured stderr
   (2026-10-20 08:38: "exited with code 1", cause nowhere).
3. MTProto history backfill bulk-inserted without a single log line
   (the 08:39 batch was indistinguishable from live processing).
4. The console formatter dropped the date — and under the supervisor the
   console IS gateway.log, so same-time-of-day lines from different days
   were indistinguishable during forensics.
5. A failed catalog write was swallowed at DEBUG (later reads report
   "(not cached)" with no explanation in the log).
"""

from __future__ import annotations

import logging
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

# ── ④ the console/forensic log carries a full date ───────────────────────────

def test_console_formatter_stamps_the_date():
    """gateway.log is the console stream under the supervisor — its lines must
    start with YYYY-MM-DD or same-time lines from different days collide."""
    from navig.core.logging import NavigConsoleFormatter

    fmt = NavigConsoleFormatter(use_color=False)
    rec = logging.LogRecord("navig.t", logging.INFO, "x.py", 1, "hello", None, None)
    out = fmt.format(rec)
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", out), f"no date in {out!r}"


# ── ① deck room post: business connection + an audit line ────────────────────

async def test_deck_room_post_sends_as_the_business_connection(monkeypatch, log_messages):
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck.routes import telegram_manager as tm

    chan = MagicMock()
    chan.send_message = AsyncMock(return_value={"message_id": 7})
    monkeypatch.setattr(tm, "_channel", lambda request: chan)
    monkeypatch.setattr(
        "navig.telegram.business.bcid_for_chat", lambda cid: "bc9"
    )

    app = web.Application()
    app.router.add_post("/api/deck/telegram/rooms/{id}/post", tm.handle_room_post)
    # Response reads must happen INSIDE the client context — on exit the
    # TestClient closes the connection and body reads raise "Connection closed".
    async with TestClient(TestServer(app)) as client:
        r = await client.post(
            "/api/deck/telegram/rooms/429106811/post", json={"text": "hello there"}
        )
        assert r.status == 200
        body = await r.json()
    assert body["ok"] is True
    chan.send_message.assert_awaited_once()
    kwargs = chan.send_message.call_args.kwargs
    assert kwargs["business_connection_id"] == "bc9", (
        "deck posted into a business room without the connection id — "
        "Telegram rejects (or diverts) exactly this send"
    )
    assert any("deck room post: chat=429106811" in m for m in log_messages), (
        "a deck-originated send must leave an audit line"
    )


async def test_deck_room_post_ordinary_room_stays_bare(monkeypatch):
    """No mapping → None → send_message behaves byte-identically to before."""
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck.routes import telegram_manager as tm

    chan = MagicMock()
    chan.send_message = AsyncMock(return_value={"message_id": 8})
    monkeypatch.setattr(tm, "_channel", lambda request: chan)
    monkeypatch.setattr("navig.telegram.business.bcid_for_chat", lambda cid: None)

    app = web.Application()
    app.router.add_post("/api/deck/telegram/rooms/{id}/post", tm.handle_room_post)
    async with TestClient(TestServer(app)) as client:
        r = await client.post("/api/deck/telegram/rooms/99/post", json={"text": "hi"})
        assert r.status == 200
    assert chan.send_message.call_args.kwargs["business_connection_id"] is None


# ── ⑤ catalog failure becomes visible, and the chat→bcid map fills ──────────

class _FakeConfig:
    """In-memory stand-in for navig.core.Config (flat dotted keys)."""

    def __init__(self) -> None:
        self.d: dict = {}

    def get(self, key, default=None):
        return self.d.get(key, default)

    def set(self, key, value, scope=None):  # noqa: A003 - mirror Config.set
        self.d[key] = value

    def save(self, scope=None):
        pass


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    fake = _FakeConfig()
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("navig.telegram.permissions._cfg", lambda: fake)
    monkeypatch.setattr("navig.telegram.business._cfg", lambda: fake)
    return fake


async def test_catalog_failure_is_a_warning_and_bcid_map_fills(cfg, monkeypatch, log_messages):
    import navig.telegram.business as b

    cfg.d["telegram.business.enabled"] = True
    b.remember_connection("conn1", owner_id=999)

    store = MagicMock()
    store.upsert_message.side_effect = RuntimeError("disk full")
    monkeypatch.setattr(b, "_store", lambda: store)

    ch = AsyncMock()
    ch.bot_token = "8490556839:ABC"
    msg = {
        "chat": {"id": 5, "title": "Biz"},
        "from": {"id": 111, "username": "bob"},
        "message_id": 7,
        "text": "hi",
        "business_connection_id": "conn1",
        "date": 0,
    }
    await b.handle_business_message(ch, msg)

    assert any("business message catalog failed" in m for m in log_messages), (
        "a swallowed catalog write must leave a WARNING — the deletion alert "
        "later reports '(not cached)' with nothing in the log explaining why"
    )
    # The same message populated the chat→connection map used by deck posts.
    assert b.bcid_for_chat(5) == "conn1"
    assert b.bcid_for_chat(404) is None
    assert b.bcid_for_chat(None) is None


# ── ③ history backfill leaves a summary line ─────────────────────────────────

async def test_history_sync_logs_its_summary(monkeypatch, log_messages):
    from navig.telegram import history as h

    class _Msg:
        def __init__(self, mid: int, text: str) -> None:
            self.id = mid
            self.message = text
            self.sender_id = 1
            self.date = "2026-10-20 12:00:00"
            self.reply_to = None
            self.document = None
            self.photo = None

    class _Ent:
        id = 7
        title = "Test chat"
        first_name = ""
        broadcast = False
        megagroup = False
        username = None
        participants_count = None

    class _Iter:
        def __init__(self, msgs):
            self._msgs = msgs
            self._i = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._i >= len(self._msgs):
                raise StopAsyncIteration
            m = self._msgs[self._i]
            self._i += 1
            return m

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_entity(self, chat):
            return _Ent()

        def iter_messages(self, ent, limit=None):
            return _Iter([_Msg(1, "hello"), _Msg(2, "https://vm.tiktok.com/ZGdxryFmF")])

    store = MagicMock()
    monkeypatch.setattr(h, "UserClient", lambda: _Client())
    monkeypatch.setattr(h, "_store", lambda: store)
    monkeypatch.setattr(h.config, "throttle", lambda: (0, 0))

    result = await h.sync_chat(123)

    assert result["messages"] == 2 and result["chat_id"] == 7
    assert any(
        m.startswith("history sync:") and "2 message(s)" in m for m in log_messages
    ), "a bulk synchronization that logs nothing is indistinguishable from live processing"
