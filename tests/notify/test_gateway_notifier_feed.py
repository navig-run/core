"""The gateway's own notifications (greeting, nudges, day wrap-up, briefing card,
heartbeat) are Feed messages: recorded once, Telegram per the kind's switch."""

from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    assert str(store._db_path()).startswith(str(tmp_path)), store._db_path()
    store.init_db()
    from navig.notify import feed, prefs

    return feed, prefs


class _Channel:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.accept = True

    async def send_message(self, chat_id: Any, text: str, **_kw: Any) -> Any:
        self.sent.append(text)
        return {"message_id": len(self.sent)} if self.accept else None


@pytest.fixture
def notifier(env, monkeypatch):
    from navig.gateway import notifications as gn

    ch = _Channel()
    n = gn.TelegramNotifier.__new__(gn.TelegramNotifier)
    n.channel = ch
    n.chat_id = 1001
    monkeypatch.setattr(gn.TelegramNotifier, "_should_suppress", lambda self, _n: False)
    return gn, n, ch


def _note(gn, *, action: str | None = None, type_: str = "routine", title: str = "Back at it"):
    meta = {"action": action} if action else {}
    return gn.Notification(type=type_, title=title, message="All quiet overnight.", metadata=meta)


async def test_a_greeting_is_filed_as_companion_and_sent(env, notifier):
    feed, _prefs = env
    gn, n, ch = notifier
    assert await n._send_notification(_note(gn, action="greeting")) is True
    assert len(ch.sent) == 1
    (item,) = feed.list_items()
    assert item["type"] == "companion" and item["grp"] == "Companion"
    assert item["title"] == "Back at it" and item["body"] == "All quiet overnight."


async def test_the_day_wrap_up_has_its_own_kind(env, notifier):
    feed, _prefs = env
    gn, n, _ch = notifier
    await n._send_notification(_note(gn, action="evening_wrapup", type_="briefing", title="Day wrap-up"))
    assert feed.list_items()[0]["type"] == "day_wrapup"


async def test_a_retry_after_a_refused_send_keeps_one_row(env, notifier):
    feed, _prefs = env
    gn, n, ch = notifier
    note = _note(gn, action="greeting")
    ch.accept = False
    assert await n._send_notification(note) is False
    ch.accept = True
    assert await n._send_notification(note) is True  # the queue's retry
    assert len(ch.sent) == 2
    assert len(feed.list_items()) == 1


async def test_telegram_off_for_the_kind_is_delivered_to_navig_os(env, notifier):
    feed, prefs = env
    gn, n, ch = notifier
    prefs.set_cell("companion", "telegram", False)
    assert await n._send_notification(_note(gn, action="idle_nudge")) is True
    assert ch.sent == []
    assert len(feed.list_items()) == 1


async def test_the_routers_alert_path_is_never_recorded_twice(env, notifier):
    feed, _prefs = env
    gn, n, ch = notifier
    note = gn.Notification(
        type="alert", title="Disk 91%", message="outpost", metadata={"_feed_id": "router"},
    )
    assert await n._send_notification(note) is True
    assert len(ch.sent) == 1
    assert feed.list_items() == []  # the router already recorded it


async def test_a_batch_records_every_item_and_sends_only_what_telegram_is_on_for(env, notifier):
    feed, prefs = env
    gn, n, ch = notifier
    prefs.set_cell("companion", "telegram", False)
    batch = [
        _note(gn, action="greeting", title="Morning"),       # companion: Telegram off
        _note(gn, type_="reminder", title="Water the plants"),  # reminder: Telegram on
    ]
    assert await n._send_batched(batch) is True
    assert len(ch.sent) == 1 and "Water the plants" in ch.sent[0] and "Morning" not in ch.sent[0]
    assert {i["title"] for i in feed.list_items()} == {"Morning", "Water the plants"}
    # A requeued batch neither re-files nor re-admits the muted item.
    assert await n._send_batched(batch) is True
    assert len(feed.list_items()) == 2 and "Morning" not in ch.sent[1]


async def test_a_batch_with_nothing_for_telegram_is_delivered(env, notifier):
    feed, prefs = env
    gn, n, ch = notifier
    prefs.set_setting("master_enabled", False)
    assert await n._send_batched([_note(gn, action="greeting"), _note(gn, action="idle_nudge")]) is True
    assert ch.sent == [] and len(feed.list_items()) == 2


async def test_the_morning_card_is_filed_as_a_briefing(env, notifier, monkeypatch):
    feed, _prefs = env
    gn, n, _ch = notifier
    from navig.telegram import briefing_cards

    monkeypatch.setattr(briefing_cards, "build_morning", lambda now, anchor: ("Good morning", None))
    monkeypatch.setattr(briefing_cards, "build_morning_rich", lambda now, anchor: ("<p>Good morning</p>", None))
    note = await gn.TelegramNotifier._morning_briefing(n)
    assert note.type == "routine"  # still tidied tomorrow
    await n._send_notification(note)
    assert feed.list_items()[0]["type"] == "briefing"
