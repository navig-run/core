"""The Feed is NAVIG's record of every message, not the deck channel's bell.

Every dispatch writes one row whatever channels are on — so a message exists with
no Telegram bot at all — and the ``deck`` cell only decides whether it ALERTS in
NAVIG OS. These pin that contract, the Feed's filters/paging, and the additive
migration of a database written before the Feed columns existed.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture
def notify(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    # The store must be the sandbox's, never the operator's real notify.db.
    assert str(store._db_path()).startswith(str(tmp_path)), store._db_path()
    store.init_db()
    from navig.notify import feed, prefs
    from navig.notify.router import get_notification_router

    return prefs, feed, get_notification_router()


class _Events:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    async def emit(self, name: str, payload: dict) -> None:
        self.sent.append((name, payload))


@pytest.fixture
def events(notify):
    _prefs, _feed, router = notify
    ev = _Events()

    class _Gw:
        system_events = ev

    prev = router._gateway
    router.bind_gateway(_Gw())
    yield ev
    router.bind_gateway(prev)


def _no_telegram(monkeypatch, outcome=(False, "no bot configured")):
    """Telegram as it is on an install with no bot: every send fails."""
    from navig.notify import telegram_routes

    calls: list[str] = []

    def deliver(type_key, text, **_kw):
        calls.append(type_key)
        return outcome

    monkeypatch.setattr(telegram_routes, "deliver", deliver)
    return calls


async def test_a_telegram_only_type_is_still_recorded_silently(notify, events, monkeypatch):
    prefs, feed, router = notify
    _no_telegram(monkeypatch, outcome=(True, "sent"))
    prefs.set_cell("reminder", "deck", False)
    prefs.set_cell("reminder", "telegram", True)

    r = await router.dispatch("reminder", "Pay rent", "today")

    assert [c["channel"] for c in r["channels"]] == ["telegram"]
    items = feed.list_items()
    assert len(items) == 1 and items[0]["title"] == "Pay rent"
    assert items[0]["read"] is True  # recorded, but it does not ring the bell
    assert feed.unread_count() == 0
    assert r["feed_id"] == items[0]["id"]
    # A silent row refreshes an open Feed; it is never a `notification` (= ring/toast).
    assert [name for name, _ in events.sent] == ["feed_item"]


async def test_with_no_telegram_the_message_still_exists(notify, events, monkeypatch):
    prefs, feed, router = notify
    calls = _no_telegram(monkeypatch)
    prefs.set_cell("reminder", "deck", True)
    prefs.set_cell("reminder", "telegram", True)

    r = await router.dispatch("reminder", "Dentist", "at 10")

    assert calls == ["reminder"]  # Telegram was tried and failed...
    items = feed.list_items()
    assert len(items) == 1 and items[0]["read"] is False  # ...the record stands, unread
    delivered = {d["channel"]: d["ok"] for d in items[0]["data"]["delivered"]}
    assert delivered == {"deck": True, "telegram": False}
    assert [name for name, _ in events.sent] == ["notification"]
    assert {c["channel"]: c["ok"] for c in r["channels"]} == {"deck": True, "telegram": False}


async def test_master_off_records_but_never_alerts(notify, monkeypatch):
    prefs, feed, router = notify
    calls = _no_telegram(monkeypatch, outcome=(True, "sent"))
    prefs.set_setting("master_enabled", False)

    r = await router.dispatch("reminder", "Quiet", "x")

    assert r["skipped"] == "master_off" and r["channels"] == []
    assert calls == []
    items = feed.list_items()
    assert len(items) == 1 and items[0]["read"] is True
    assert items[0]["data"]["skipped"] == "master_off"


async def test_a_duplicate_is_one_row(notify, monkeypatch):
    prefs, feed, router = notify
    _no_telegram(monkeypatch, outcome=(True, "sent"))
    await router.dispatch("reminder", "Same", "words")
    again = await router.dispatch("reminder", "Same", "words")
    assert again["skipped"] == "duplicate"
    assert len(feed.list_items()) == 1


async def test_a_held_copy_does_not_swallow_the_one_sent_after_resuming(notify, monkeypatch):
    from navig.notify import policy

    prefs, feed, router = notify
    calls = _no_telegram(monkeypatch, outcome=(True, "sent"))
    policy.set_policy("reminder", {"paused_until": -1, "pause_scope": "all"})
    await router.dispatch("reminder", "Same", "words")
    again = await router.dispatch("reminder", "Same", "words")
    assert again["skipped"] == "duplicate" and len(feed.list_items()) == 1
    assert again["telegram"]["rule"] == "paused"
    assert any(s["result"] == "held" for s in again["telegram"]["steps"])
    assert calls == []

    policy.set_policy("reminder", None)
    resumed = await router.dispatch("reminder", "Same", "words")
    assert "skipped" not in resumed
    assert resumed["telegram"]["outcome"] == "accepted" and len(calls) == 1
    assert (await router.dispatch("reminder", "Same", "words"))["telegram"]["rule"] == "duplicate"


async def test_media_links_and_actions_ride_on_the_row(notify, monkeypatch):
    prefs, feed, router = notify
    _no_telegram(monkeypatch, outcome=(True, "sent"))
    await router.dispatch(
        "weigh_in",
        "Weight this morning?",
        "Last time: 80 kg",
        media=[{"kind": "image", "url": "https://example.invalid/a.jpg"}],
        links=[{"label": "Open Health", "app": "life"}],
        actions=[{"id": "log", "label": "Log", "route": "/telegram/bot/weigh-in", "input": "number"}],
    )
    (item,) = feed.list_items()
    assert item["grp"] == "Health"
    assert item["data"]["media"][0]["kind"] == "image"
    assert item["data"]["links"][0]["app"] == "life"
    assert item["data"]["actions"][0]["id"] == "log"


def test_filters_groups_and_keyset_paging(notify):
    _prefs, feed, _router = notify
    for i in range(5):
        feed.append("weigh_in", f"weight {i}")
    feed.append("tiktok", "a video", "funny cat")
    feed.append("goal_digest", "Goal — cycle 1")

    assert [i["title"] for i in feed.list_items(grp="Media")] == ["a video"]
    assert len(feed.list_items(type_key="weigh_in")) == 5
    assert [i["title"] for i in feed.list_items(q="cat")] == ["a video"]

    page1 = feed.list_items(limit=3)
    page2 = feed.list_items(limit=3, before=page1[-1]["seq"])
    page3 = feed.list_items(limit=3, before=page2[-1]["seq"])
    titles = [i["title"] for i in page1 + page2 + page3]
    assert len(titles) == 7 and len(set(titles)) == 7  # no gap, no repeat

    by_grp = {g["grp"]: g for g in feed.groups()}
    assert by_grp["Health"]["total"] == 5 and by_grp["Health"]["unread"] == 5
    assert by_grp["Media"]["total"] == 1
    assert feed.unread_count(grp="Health") == 5
    assert feed.mark_all_read(grp="Health") == 5
    assert feed.unread_count() == 2


def test_archive_hides_but_keeps(notify):
    _prefs, feed, _router = notify
    item = feed.append("report", "PREFLIGHT all green")
    assert feed.set_archived(item["id"]) is True
    assert feed.list_items() == []
    assert [i["id"] for i in feed.list_items(include_archived=True)] == [item["id"]]
    assert [i["id"] for i in feed.list_items(archived_only=True)] == [item["id"]]
    feed.set_archived(item["id"], False)
    assert feed.list_items(archived_only=True) == []
    feed.set_archived(item["id"])
    assert feed.get(item["id"])["read"] is True  # archiving also clears the bell
    assert feed.set_archived("nope") is False


def test_dedupe_makes_an_ingest_idempotent(notify):
    _prefs, feed, _router = notify
    a = feed.append("mail_forward", "support@ — hello", dedupe="cf:evt-1", source="external")
    b = feed.append("mail_forward", "support@ — hello", dedupe="cf:evt-1", source="external")
    assert a["id"] == b["id"]
    assert len(feed.list_items()) == 1
    assert feed.list_items()[0]["source"] == "external"


def test_retention_is_measured_in_days(notify):
    _prefs, feed, _router = notify
    from navig.notify import store

    feed.append("report", "old")
    feed.append("report", "new")
    old = (datetime.now(timezone.utc) - timedelta(days=400)).isoformat(timespec="seconds")
    c = store.conn()
    with c:
        c.execute("UPDATE notify_feed SET created_at = ? WHERE title = 'old'", (old,))
    assert feed.retention_days() == 180
    assert feed.prune() == 1
    assert [i["title"] for i in feed.list_items()] == ["new"]


def test_every_new_kind_is_filed_under_a_named_group():
    from navig.notify.types import NOTIFICATION_TYPES, category_for_type

    for t in NOTIFICATION_TYPES:
        assert category_for_type(t["key"]) == t["category"], t
    assert category_for_type("signal:shop") == "Signals"
    assert category_for_type("never-registered") == "Other"


def test_a_database_from_before_the_feed_columns_migrates(tmp_path, monkeypatch):
    """An install upgraded in place: its notify_feed has none of the new columns and
    its rows must survive, filed by type."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    db = store._db_path()
    assert str(db).startswith(str(tmp_path)), db
    db.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(db)
    raw.executescript(
        "CREATE TABLE notify_feed (id TEXT PRIMARY KEY, type TEXT NOT NULL, title TEXT NOT NULL,"
        " body TEXT, priority TEXT NOT NULL DEFAULT 'normal', data TEXT, created_at TEXT NOT NULL,"
        " read INTEGER NOT NULL DEFAULT 0);"
    )
    raw.execute(
        "INSERT INTO notify_feed VALUES ('old1', 'goal_digest', 'Goal — cycle 3', '', 'normal', ?, ?, 0)",
        (json.dumps({}), datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    raw.commit()
    raw.close()

    store.init_db()
    monkeypatch.setattr(store, "_initialised", None)
    store.init_db()  # twice: the migration is idempotent

    from navig.notify import feed

    cols = {r[1] for r in store.conn().execute("PRAGMA table_info(notify_feed)").fetchall()}
    assert {"grp", "source", "dedupe", "archived"} <= cols
    (item,) = feed.list_items(grp="Agent")
    assert item["id"] == "old1" and item["grp"] == "Agent" and item["source"] == "navig"


async def test_email_with_no_recipient_is_skipped_not_failed(notify, monkeypatch):
    prefs, feed, router = notify
    _no_telegram(monkeypatch, outcome=(True, "sent"))
    sent: list[str] = []

    async def _send_email(to, subject, body):
        sent.append(to)
        return True, "sent"

    import navig.notify.email as email_mod

    monkeypatch.setattr(email_mod, "send_email", _send_email)
    from navig.notify import health

    recorded: list[str] = []
    monkeypatch.setattr(health, "record", lambda ch, ok, detail: recorded.append(ch))

    r = await router.dispatch("briefing", "Brief", "today")  # briefing defaults include email
    assert "email" not in {c["channel"] for c in r["channels"]}
    assert sent == [] and "email" not in recorded  # no attempt, no health alarm
    (item,) = feed.list_items()
    assert item["data"]["not_set_up"] == ["email"]
    assert all(d["ok"] for d in item["data"]["delivered"])

    prefs.set_setting("target_email", "me@example.invalid")
    await router.dispatch("briefing", "Brief 2", "tomorrow")
    assert sent == ["me@example.invalid"]  # set up → sent as before
