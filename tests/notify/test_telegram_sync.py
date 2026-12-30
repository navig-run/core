"""The Feed and Telegram stay in step: read on one side is read on the other, and a
deleted row takes its Telegram message with it (or says why it could not)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

BOT = 777
ME = 42
CHANNEL = -1001


@pytest.fixture
def feed(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.notify import feed, store, telegram_routes, telegram_sync
    from navig.telegram import chat_tidy

    monkeypatch.setattr(store, "_initialised", False)
    store.init_db()
    assert str(store._db_path()).startswith(str(tmp_path))
    monkeypatch.setattr(telegram_routes, "_token", lambda: f"{BOT}:x")
    monkeypatch.setattr(chat_tidy, "_protected", lambda: set())

    async def quiet(_ids):
        return None

    monkeypatch.setattr(telegram_sync, "_announce", quiet)
    return feed


def _row(rid, chat, mid, sent_at=None, *, read=False, created_at=None, **data):
    rec = {"chat_id": chat, "message_id": mid}
    if sent_at is not None:
        rec["sent_at"] = sent_at
    return {"id": rid, "read": read, "created_at": created_at or "", "data": {"_tg": rec, **data}}


def _store(rid, chat, mid, sent_at, *, read=False):
    """Put a row in the real (temporary) store."""
    from navig.notify import store

    row = _row(rid, chat, mid, sent_at, read=read)
    c = store.conn()
    with c:
        c.execute(
            "INSERT INTO notify_feed (id, created_at, type, title, body, read, data) VALUES (?,?,?,?,?,?,?)",
            (rid, datetime.now(timezone.utc).isoformat(timespec="seconds"), "report", rid, "", int(read),
             json.dumps(row["data"])),
        )


# ── deleting ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ({"ok": True}, "deleted"),
        ({"ok": False, "description": "Bad Request: message to delete not found"}, "deleted"),
        ({"ok": False, "description": "Bad Request: message can't be deleted for everyone"}, "too_old"),
        ({"ok": False, "description": "Forbidden: bot was blocked by the user"}, "failed"),
    ],
)
def test_delete_copy_reports_what_telegram_did(feed, monkeypatch, answer, outcome):
    from navig.notify import telegram_routes, telegram_sync

    calls = []
    monkeypatch.setattr(telegram_routes, "_call", lambda m, p: calls.append((m, p)) or answer)
    assert telegram_sync.delete_copy(_row("a", ME, 5)) == outcome
    assert calls == [("deleteMessage", {"chat_id": ME, "message_id": 5})]


def test_delete_copy_without_a_copy_calls_nothing(feed, monkeypatch):
    from navig.notify import telegram_routes, telegram_sync

    monkeypatch.setattr(telegram_routes, "_call", lambda *a: pytest.fail("nothing to delete"))
    assert telegram_sync.delete_copy({"data": {}}) == "none"
    assert telegram_sync.delete_copy({"data": {"_tg": {"state": "failed"}}}) == "none"


def test_delete_copy_keeps_an_unanswered_question(feed, monkeypatch):
    from navig.notify import telegram_routes, telegram_sync
    from navig.telegram import chat_tidy

    monkeypatch.setattr(chat_tidy, "_protected", lambda: {(ME, 5)})
    monkeypatch.setattr(telegram_routes, "_call", lambda *a: pytest.fail("its buttons are needed"))
    assert telegram_sync.delete_copy(_row("a", ME, 5)) == "pending"


def test_delete_copy_takes_every_message_of_a_long_row(feed, monkeypatch):
    from navig.notify import telegram_routes, telegram_sync

    gone = []
    monkeypatch.setattr(telegram_routes, "_call", lambda _m, p: gone.append(p["message_id"]) or {"ok": True})
    row = _row("a", ME, 6)
    row["data"]["_tg"]["messages"] = [{"chat_id": ME, "message_id": 5}, {"chat_id": ME, "message_id": 6}]
    assert telegram_sync.delete_copy(row) == "deleted"
    assert gone == [5, 6]


# ── read in Telegram → read here ─────────────────────────────────────────────


def _chat(chat_id=ME, *, private=True, read_max=0, unread=()):
    from navig.notify.telegram_sync import ChatState

    return ChatState(chat_id, private, read_max, list(unread))


def test_private_chat_is_matched_on_time_not_id():
    from navig.notify.telegram_sync import rows_read_there

    rows = [_row("old", ME, 900, 100), _row("same", ME, 901, 200), _row("new", ME, 902, 300)]
    # The operator's side numbers the unread message 7; only its time compares.
    assert rows_read_there(rows, _chat(unread=[(7, 200)]), asked_at=1000) == ["old"]
    assert rows_read_there(rows, _chat(), asked_at=1000) == ["old", "same", "new"]


def test_a_message_sent_during_the_pass_is_not_called_read():
    from navig.notify.telegram_sync import rows_read_there

    assert rows_read_there([_row("late", ME, 9, 1000)], _chat(), asked_at=1000) == []


def test_channel_is_matched_on_id():
    from navig.notify.telegram_sync import rows_read_there

    rows = [_row("a", CHANNEL, 5), _row("b", CHANNEL, 6), _row("dm", ME, 1, 1)]
    assert rows_read_there(rows, _chat(CHANNEL, private=False, read_max=5), asked_at=1000) == ["a"]


def test_legacy_rows_get_slack_and_kept_unread_rows_stay():
    from navig.notify.telegram_sync import rows_read_there

    created = datetime.fromtimestamp(1000, timezone.utc).isoformat()
    legacy = _row("legacy", ME, 9, created_at=created)
    assert rows_read_there([legacy], _chat(unread=[(1, 1100)]), asked_at=5000) == []
    assert rows_read_there([legacy], _chat(unread=[(1, 1300)]), asked_at=5000) == ["legacy"]
    kept = _row("kept", ME, 9, 100, _keep_unread=True)
    assert rows_read_there([kept], _chat(), asked_at=5000) == []


# ── read here → read in Telegram ─────────────────────────────────────────────


def test_read_position_stops_at_the_first_unread_or_unknown():
    from navig.notify.telegram_sync import read_position

    a, b, c = _row("a", ME, 1, 100, read=True), _row("b", ME, 2, 200), _row("c", ME, 3, 300, read=True)
    unread = [(11, 100), (12, 200), (13, 300)]
    assert read_position([a, b, c], _chat(unread=unread)) == 11
    assert read_position([a, c], _chat(unread=unread)) == 11  # 12 is not from the Feed
    b["read"] = True
    assert read_position([a, b, c], _chat(unread=unread)) == 13
    assert read_position([b, c], _chat(unread=unread)) is None


def test_one_known_row_does_not_vouch_for_two_messages_in_a_second():
    from navig.notify.telegram_sync import read_position

    unread = [(11, 100), (12, 100)]
    a = _row("a", ME, 1, 100, read=True)
    assert read_position([a], _chat(unread=unread)) is None
    assert read_position([a, _row("b", ME, 2, 100, read=True)], _chat(unread=unread)) == 12


# ── a whole pass ─────────────────────────────────────────────────────────────


class Client:
    def __init__(self, *dialogs):
        self.dialogs, self.acked = dialogs, []

    async def iter_dialogs(self, limit):
        for d in self.dialogs:
            yield d

    async def get_me(self):
        return SimpleNamespace(id=ME)

    async def iter_messages(self, entity, limit, min_id=0, max_id=0, reverse=False):
        for mid, at, out in entity.messages if reverse else reversed(entity.messages):
            if mid > min_id and (not max_id or mid < max_id):
                yield SimpleNamespace(id=mid, out=out, date=datetime.fromtimestamp(at, timezone.utc))

    async def send_read_acknowledge(self, entity, max_id):
        self.acked.append((entity.name, max_id))


def _dialog(did, read_max, unread, messages=(), **entity):
    e = SimpleNamespace(name=did, messages=messages, **entity)
    return SimpleNamespace(
        id=did, entity=e, unread_count=unread, dialog=SimpleNamespace(read_inbox_max_id=read_max)
    )


def test_a_pass_syncs_both_ways(feed):
    from navig.notify import telegram_sync

    _store("seen-there", ME, 1, 100)
    _store("seen-here", ME, 2, 200, read=True)
    _store("new", ME, 3, 300)
    client = Client(_dialog(BOT, 50, 2, [(51, 200, False), (52, 250, True), (53, 300, False)]))

    assert asyncio.run(telegram_sync.sync_once(client)) == {"read_here": 1, "read_there": 1}
    assert feed.get("seen-there")["read"] and not feed.get("new")["read"]
    assert client.acked == [(BOT, 51)]


def test_a_group_is_never_acknowledged_and_a_forum_is_skipped(feed):
    from navig.notify import telegram_sync

    _store("g", -5, 7, 100, read=True)
    _store("f", CHANNEL, 7, 100)
    client = Client(_dialog(-5, 6, 1, [(7, 100, False)]), _dialog(CHANNEL, 99, 0, forum=True))
    assert asyncio.run(telegram_sync.sync_once(client)) == {"read_here": 0, "read_there": 0}
    assert client.acked == []


def test_rows_sent_to_someone_else_are_not_matched_to_my_chat(feed):
    from navig.notify import telegram_sync

    for other in (7, 999):  # whichever id a set yields first
        _store(f"theirs-{other}", other, 1, 100)
        _store(f"theirs-read-{other}", other, 2, 200, read=True)
    bot_chat = _dialog(BOT, 50, 1, [(51, 200, False)])
    assert asyncio.run(telegram_sync.sync_once(Client(bot_chat))) == {"read_here": 0, "read_there": 0}

    _store("mine", ME, 3, 150)
    client = Client(bot_chat)
    assert asyncio.run(telegram_sync.sync_once(client)) == {"read_here": 1, "read_there": 0}
    assert feed.get("mine")["read"] and not feed.get("theirs-7")["read"]
    assert client.acked == []


def test_a_message_already_read_there_does_not_vouch_for_a_new_one(feed):
    from navig.notify import telegram_sync

    _store("known", ME, 1, 100, read=True)
    # 50 is that row, read in Telegram; 51 is a chat reply of the same second the Feed never saw.
    client = Client(_dialog(BOT, 50, 1, [(49, 90, False), (50, 100, False), (51, 100, False)]))
    assert asyncio.run(telegram_sync.sync_once(client))["read_there"] == 0
    assert client.acked == []

    _store("known-too", ME, 2, 100, read=True)
    asyncio.run(telegram_sync.sync_once(client))
    assert client.acked == [(BOT, 51)]


def test_nothing_sent_to_telegram_means_no_dialog_is_read(feed):
    from navig.notify import telegram_sync

    client = SimpleNamespace(iter_dialogs=lambda **k: pytest.fail("no reason to look"))
    assert asyncio.run(telegram_sync.sync_once(client)) == {"read_here": 0, "read_there": 0}


def test_unread_by_hand_survives_the_sync(feed):
    from navig.notify import telegram_sync

    _store("a", ME, 1, 100, read=True)
    assert feed.mark_read("a", False)
    asyncio.run(telegram_sync.sync_once(Client(_dialog(BOT, 50, 0))))
    assert not feed.get("a")["read"]


def test_pressing_a_button_marks_the_row_read(feed):
    from navig.notify import telegram_sync

    _store("a", ME, 1, 100)
    _store("b", ME, 2, 200)
    asyncio.run(telegram_sync.note_touched(ME, 1))
    asyncio.run(telegram_sync.note_touched("x", None))
    assert feed.get("a")["read"] and not feed.get("b")["read"]


# ── the routes NAVIG OS calls ────────────────────────────────────────────────


def _api(path_body):
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck.routes import notify as r

    async def go():
        app = web.Application()
        app.router.add_post("/feed/{id}/read", r.handle_notify_feed_read)
        app.router.add_post("/feed/{id}/delete", r.handle_notify_feed_delete)
        async with TestClient(TestServer(app)) as c:
            out = []
            for path, body in path_body:
                res = await c.post(path, json=body)
                out.append((res.status, (await res.json()).get("data")))
            return out

    return asyncio.run(go())


def test_delete_route_removes_the_row_and_says_what_happened_to_the_copy(feed, monkeypatch):
    from navig.notify import telegram_routes

    monkeypatch.setattr(
        telegram_routes, "_call", lambda *a: {"ok": False, "description": "message can't be deleted"}
    )
    _store("a", ME, 1, 100)
    first, again = _api([("/feed/a/delete", {}), ("/feed/a/delete", {})])
    assert first == (200, {"deleted": True, "telegram": "too_old", "unread_count": 0})
    assert again[0] == 404
    assert feed.get("a") is None


def test_read_route_reads_and_unreads(feed):
    _store("a", ME, 1, 100)
    read, unread = _api([("/feed/a/read", {}), ("/feed/a/read", {"read": False})])
    assert read[1] == {"read": True, "unread_count": 0}
    assert unread[1] == {"read": False, "unread_count": 1}


# ── rewriting a message that grew ───────────────────────────────────────────


def test_a_grown_row_is_rewritten_and_unread_again(feed, monkeypatch):
    from navig.notify import telegram_routes, telegram_sync

    calls = []
    monkeypatch.setattr(telegram_routes, "_call", lambda method, payload: calls.append((method, payload)) or {"ok": True})
    row = feed.append("mail_priority", "Shop", "one", read=True,
                      data={"_tg": {"chat_id": 42, "message_id": 7}, "actions": [1]})
    assert telegram_sync.edit_copy(row, "<b>Shop</b> · 2", keyboard=[[{"text": "x", "callback_data": "y"}]])
    assert feed.revise(row["id"], "Shop · 2", "one\ntwo", data={"actions": [1, 2]})
    now = feed.get(row["id"])
    assert (now["title"], now["body"], now["read"]) == ("Shop · 2", "one\ntwo", False)
    assert now["data"]["actions"] == [1, 2] and now["data"]["_tg"]["message_id"] == 7
    (method, payload), = calls
    assert method == "editMessageText" and payload["message_id"] == 7 and payload["text"] == "<b>Shop</b> · 2"
    assert not feed.revise("gone", "a", "b")


def test_a_message_telegram_no_longer_has_is_not_edited(monkeypatch):
    from navig.notify import telegram_routes, telegram_sync

    item = {"data": {"_tg": {"chat_id": 42, "message_id": 7}}}
    monkeypatch.setattr(telegram_routes, "_call", lambda *a: {"ok": False, "description": "message to edit not found"})
    assert telegram_sync.edit_copy(item, "x") is False
    monkeypatch.setattr(telegram_routes, "_call", lambda *a: {"ok": False, "description": "message is not modified"})
    assert telegram_sync.edit_copy(item, "x") is True
    assert telegram_sync.edit_copy({"data": {}}, "x") is False
