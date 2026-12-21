"""`navig.notify.publish` — producers that render their own Telegram message still
record in the Feed first and obey the per-type switches; and `notify_operator(kind=)`
is that contract for every plugin that used to call the Bot API directly."""

from __future__ import annotations

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    assert str(store._db_path()).startswith(str(tmp_path)), store._db_path()
    store.init_db()
    from navig.notify import feed, prefs, publish

    return prefs, feed, publish


def test_split_title_reads_telegram_html():
    from navig.notify.publish import split_title

    title, body = split_title("<b>📋 NAVIG · 12 tasks due</b>\n\n1. Decide &amp; ship<br>2. Send")
    assert title == "📋 NAVIG · 12 tasks due"
    assert body == "1. Decide & ship\n2. Send"
    assert split_title("   \n ") == ("", "")


def test_telegram_on_sends_through_the_producers_own_renderer(env):
    prefs, feed, publish = env
    calls: list[str] = []
    res = publish.publish_sync("tasks_due", "12 tasks due", "1. x", telegram=lambda: calls.append("tg") or True)
    assert calls == ["tg"]
    assert {c["channel"]: c["ok"] for c in res["channels"]} == {"deck": True, "telegram": True}
    (item,) = feed.list_items()
    assert item["type"] == "tasks_due" and item["grp"] == "Reports" and item["read"] is False
    assert {d["channel"] for d in item["data"]["delivered"]} == {"deck", "telegram"}


def test_telegram_switched_off_is_recorded_not_sent(env):
    prefs, feed, publish = env
    prefs.set_cell("tiktok", "telegram", False)
    calls: list[str] = []
    res = publish.publish_sync("tiktok", "TikTok — a video", telegram=lambda: calls.append("tg") or True)
    assert calls == []
    assert [c["channel"] for c in res["channels"]] == ["deck"]
    assert len(feed.list_items()) == 1


def test_no_bot_at_all_still_records(env):
    _prefs, feed, publish = env
    res = publish.publish_sync("weigh_in", "Weight this morning?", telegram=None)
    tg = next(c for c in res["channels"] if c["channel"] == "telegram")
    assert tg["ok"] is False and tg["detail"] == "no telegram renderer"
    assert feed.list_items()[0]["title"] == "Weight this morning?"


def test_other_channels_get_the_plain_text(env, monkeypatch):
    prefs, _feed, publish = env
    from navig.notify import pushover

    got: list[tuple] = []
    monkeypatch.setattr(pushover, "send_notification", lambda *a: got.append(a) or (True, "ok"))
    prefs.set_cell("mail_otp", "pushover", True)
    res = publish.publish_sync("mail_otp", "Code for your bank", "expires in 10 min", telegram=lambda: True)
    assert {c["channel"] for c in res["channels"]} == {"deck", "telegram", "pushover"}
    assert got and got[0][1] == "Code for your bank"


def test_master_off_records_silently_and_sends_nothing(env):
    prefs, feed, publish = env
    prefs.set_setting("master_enabled", False)
    calls: list[str] = []
    res = publish.publish_sync("companion", "Good morning", telegram=lambda: calls.append("tg") or True)
    assert res["skipped"] == "master_off" and calls == []
    assert feed.list_items()[0]["read"] is True


async def test_async_publish_awaits_the_gateway_sender_and_announces(env):
    _prefs, feed, publish = env
    from navig.notify.router import get_notification_router

    events: list[str] = []

    class _Ev:
        async def emit(self, name, payload):
            events.append(name)

    class _Gw:
        system_events = _Ev()

    router = get_notification_router()
    prev = router._gateway
    router.bind_gateway(_Gw())
    try:
        async def send():
            return 42  # a message id

        res = await publish.publish("transcript", "Transcript", "Law of the mirror…", telegram_async=send)
    finally:
        router.bind_gateway(prev)
    assert {c["channel"]: c["ok"] for c in res["channels"]} == {"deck": True, "telegram": True}
    assert events == ["notification"]
    assert feed.list_items()[0]["grp"] == "Media"


# ── notify_operator(kind=…) ───────────────────────────────────────────────────


@pytest.fixture
def operator(env, monkeypatch):
    from navig.messaging import notify_operator as no

    sent: list[str] = []
    state = {"ok": True}

    def deliver(text, **_kw):
        sent.append(text)
        return state["ok"]

    monkeypatch.setattr(no, "_deliver", deliver)
    monkeypatch.setattr(no, "resolve_operator_chat_id", lambda: "1001")
    return no, sent, state, env[1]


def test_without_kind_it_is_the_bare_transport(operator):
    no, sent, _state, feed = operator
    assert no.notify_operator("<b>raw</b>") is True
    assert sent == ["<b>raw</b>"]
    assert feed.list_items() == []  # the router's own transport records nothing twice


def test_with_kind_it_records_and_sends(operator):
    no, sent, _state, feed = operator
    assert no.notify_operator("<b>📧 One-time code — Money</b>\nYour code", kind="mail_otp") is True
    assert sent and feed.list_items()[0]["title"] == "📧 One-time code — Money"


def test_a_refused_send_is_false_and_its_retry_is_one_row(operator):
    no, _sent, state, feed = operator
    state["ok"] = False
    assert no.notify_operator("<b>📧 Partner Center</b>\nprocessed", kind="mail_priority") is False
    assert no.notify_operator("<b>📧 Partner Center</b>\nprocessed", kind="mail_priority") is False
    assert len(feed.list_items()) == 1  # the caller's retry did not copy the row


def test_with_no_chat_configured_the_feed_has_it(operator, monkeypatch):
    no, sent, _state, feed = operator
    monkeypatch.setattr(no, "resolve_operator_chat_id", lambda: None)
    assert no.notify_operator("<b>🗓 Échéances</b>\nRien", kind="deadlines") is True
    assert sent == []
    assert feed.list_items()[0]["type"] == "deadlines"


def test_with_telegram_off_for_the_kind_the_feed_has_it(operator, env):
    no, sent, _state, feed = operator
    env[0].set_cell("mail_priority", "telegram", False)
    assert no.notify_operator("<b>📨 support@</b>\nhello", kind="mail_priority") is True
    assert sent == []
    assert len(feed.list_items()) == 1


def test_email_with_no_recipient_is_not_a_failed_delivery(env, monkeypatch):
    """Regression (live 2026-12-15..18): briefings publish through here, not the
    router, so every brief recorded a red "email failed" for a channel with no
    recipient. It must be skipped, kept out of channel health, and named instead."""
    prefs, feed, publish = env
    from navig.notify import email, health

    sent: list[tuple] = []
    async def fake_send(*a):
        sent.append(a)
        return False, "no recipient"

    monkeypatch.setattr(email, "send_email", fake_send)
    seen: list[str] = []
    monkeypatch.setattr(health, "record", lambda ch, ok, detail="": seen.append(ch))
    prefs.set_cell("briefing", "email", True)
    assert prefs.get_target("email") == ""
    res = publish.publish_sync("briefing", "Morning Briefing", "body", telegram=lambda: True)
    assert sent == []
    assert "email" not in {c["channel"] for c in res["channels"]}
    assert "email" not in seen
    (item,) = feed.list_items()
    assert item["data"]["not_set_up"] == ["email"]
    assert all(d["ok"] for d in item["data"]["delivered"])


def test_email_with_a_recipient_is_still_tried(env, monkeypatch):
    prefs, feed, publish = env
    from navig.notify import email

    sent: list[tuple] = []

    async def fake_send(to, title, body):
        sent.append((to, title))
        return True, "sent"

    monkeypatch.setattr(email, "send_email", fake_send)
    prefs.set_cell("briefing", "email", True)
    prefs.set_setting("target_email", "someone@example.invalid")
    res = publish.publish_sync("briefing", "Morning Briefing", "body", telegram=lambda: True)
    assert sent == [("someone@example.invalid", "Morning Briefing")]
    assert {c["channel"]: c["ok"] for c in res["channels"]}["email"] is True
    assert "not_set_up" not in feed.list_items()[0]["data"]
