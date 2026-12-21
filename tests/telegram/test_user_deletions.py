"""Deletion watching on the owner's own account: the sweep is the source of truth.

The business catcher hears about deletions from a webhook it was given; a user
account is never told which private chat a deletion came from, so here the catalog
is the witness and ``getMessages`` is the question. These tests pin the parts that
decide what the operator sees:

  classify — an ordinary deletion is loud, a timer and a cleared chat are not.
  write    — a dry run leaves the record untouched.
  alert    — quiet reasons are recorded but never announced.

Everything is offline: a fake client answers ``getMessages`` for the ids that are
still there and returns ``None`` for the ones that are gone, which is exactly the
shape Telethon gives back.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import navig.telegram.user_deletions as ud
from navig.store.telegram_catalog import TelegramCatalogStore

DAY = 86_400.0
SENT = "2026-01-01T00:00:00+00:00"
SENT_TS = 1_767_225_600.0


class _FakeCfg:
    def __init__(self) -> None:
        self.d: dict = {}

    def get(self, key, default=None):
        return self.d.get(key, default)

    def set(self, key, value, scope=None):  # noqa: A003
        self.d[key] = value

    def save(self, scope=None):
        pass


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    fake = _FakeCfg()
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    # Alerts are filed in the Feed: prove its store is the temp one, never the real Feed.
    from navig.notify import store as feed_store

    monkeypatch.setattr(feed_store, "_initialised", None)
    assert str(feed_store._db_path()).startswith(str(tmp_path)), feed_store._db_path()
    monkeypatch.setattr(ud, "_cfg", lambda: fake)
    # Offline by default: no bot, so delivery falls back to Saved Messages. The real
    # resolver would read the vault and could reach the live bot.
    monkeypatch.setattr(ud, "_bot_channel", lambda: None)
    monkeypatch.setattr(ud, "_owner_chat", lambda: "4242")
    return fake


class _Bot:
    """A DirectBotChannel stand-in: records sendMessage, answers ok or a refusal."""

    def __init__(self, ok=True):
        self.ok = ok
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method, data=None):
        self.calls.append((method, dict(data or {})))
        return {"message_id": 1} if self.ok else None


@pytest.fixture
def store(tmp_path):
    return TelegramCatalogStore(db_path=tmp_path / "catalog.db")


def _seed(store, ids, *, chat_id=5, title="Ada", date=SENT, kind="text"):
    store.upsert_room(chat_id, type="user", title=title)
    for mid in ids:
        store.upsert_message(chat_id, mid, text=f"m{mid}", kind=kind, date=date,
                             raw={"out": False})


class _Msg:
    def __init__(self, mid):
        self.id = mid


class _Client:
    """``getMessages``: present ids come back, missing ids come back as ``None``."""

    def __init__(self, present, *, sends=None, entity=None):
        self.present = set(present)
        self.asked: list[list[int]] = []
        self.sent: list[tuple] = [] if sends is None else sends
        self.entity = entity
        self.handlers: list = []

    async def get_messages(self, entity, ids):
        self.asked.append(list(ids))
        return [_Msg(i) if i in self.present else None for i in ids]

    async def get_entity(self, peer):
        if self.entity is None:
            raise ValueError("entity is gone")
        return self.entity

    async def send_message(self, peer, text):
        self.sent.append((peer, text))

    def add_event_handler(self, handler, event):
        self.handlers.append(handler)

    def remove_event_handler(self, handler):
        if handler in self.handlers:
            self.handlers.remove(handler)


def test_defaults_are_digest_and_recording(cfg):
    assert ud.mode() == "digest"
    assert ud.record_enabled() is True
    assert ud.days() == 14
    assert ud.per_chat() == 300
    assert ud.target_chat() is None


def test_mode_off_stops_recording_and_a_bad_mode_is_refused(cfg):
    ud.set_mode("off")
    assert ud.mode() == "off"
    assert ud.record_enabled() is False
    ud.set_mode("instant")
    assert ud.record_enabled() is True
    with pytest.raises(ValueError):
        ud.set_mode("shout")


@pytest.mark.parametrize("value", [0, 366])
def test_window_bounds_are_enforced(cfg, value):
    with pytest.raises(ValueError):
        ud.set_days(value)


@pytest.mark.parametrize("value", [9, 5001])
def test_per_chat_bounds_are_enforced(cfg, value):
    with pytest.raises(ValueError):
        ud.set_per_chat(value)


def test_target_can_be_set_and_cleared(cfg):
    ud.set_target_chat("-1001234567890")
    assert str(ud.target_chat()) == "-1001234567890"
    ud.set_target_chat(None)
    assert ud.target_chat() is None
    ud.set_target_chat("me")
    assert ud.target_chat() == "me"
    ud.set_target_chat("bot")
    assert ud.target_chat() is None


async def test_default_alert_is_sent_by_the_bot_to_the_owner(cfg, monkeypatch):
    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    client = _Client(present=())
    sent = await ud.deliver(client, "🗑 hello")
    assert sent == {"sent": True, "via": "bot"}
    assert bot.calls == [("sendMessage", {"chat_id": "4242", "text": "🗑 hello"})]
    assert client.sent == []  # the account itself posts nothing


async def test_a_refused_bot_send_falls_back_to_saved_messages(cfg, monkeypatch):
    monkeypatch.setattr(ud, "_bot_channel", lambda: _Bot(ok=False))
    client = _Client(present=())
    sent = await ud.deliver(client, "x")
    assert sent["via"] == "saved" and sent["fallback"] == "bot refused"
    assert client.sent == [("me", "x")]


async def test_target_me_keeps_saved_messages_even_with_a_bot(cfg, monkeypatch):
    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    ud.set_target_chat("me")
    client = _Client(present=())
    assert (await ud.deliver(client, "x"))["via"] == "saved"
    assert bot.calls == [] and client.sent == [("me", "x")]


async def test_digest_quotes_what_the_deleted_messages_said(cfg, store, monkeypatch):
    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _seed(store, (90, 91), date=recent)
    ud.set_mode("digest")
    rep = await ud.sweep(_Client(present=(90,), entity=object()), store)
    assert rep["notify"]["via"] == "bot"
    call = bot.calls[0][1]
    assert call["parse_mode"] == "HTML"
    assert "<b>Ada</b> · 1" in call["text"]
    assert "<blockquote>m91</blockquote>" in call["text"] and "m90" not in call["text"]


async def test_a_refused_rich_alert_is_resent_plain(cfg, monkeypatch):
    class _PickyBot(_Bot):
        async def _api_call(self, method, data=None):
            self.calls.append((method, dict(data or {})))
            return None if (data or {}).get("parse_mode") else {"message_id": 2}

    bot = _PickyBot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    monkeypatch.setattr(ud, "_owner_chat", lambda: "42")
    sent = await ud.deliver(_Client(present=()), "plain", html="<b>rich</b>")
    assert sent["via"] == "bot"
    assert [c[1].get("parse_mode") for c in bot.calls] == ["HTML", None]
    assert bot.calls[1][1]["text"] == "plain"


_NOW = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)


def _row(chat_id, mid, *, title="Ada", sender_id=7, sender="Ada", text="hi",
         reason=None, at="2026-12-12T19:00:00Z", room_type="business"):
    return {"chat_id": chat_id, "message_id": mid, "room_title": title, "room_type": room_type,
            "sender_id": sender_id, "sender_name": sender, "text": text,
            "deleted_reason": reason, "deleted_at": at, "kind": "business"}


def test_the_list_groups_by_chat_and_reads_in_order():
    rows = [_row(1, 3, text="third"), _row(1, 2, text="second"), _row(2, 9, title="Bob")]
    html = ud.list_html(rows, owner="7", now=_NOW)
    assert html.count("<b>Ada</b>") == 1 and "<b>Bob</b>" in html
    assert html.index("<b>Ada</b>") < html.index("<b>Bob</b>")
    assert html.index("second") < html.index("third")
    assert "<b>You:</b> third" in html            # the owner's own words say so
    assert "3 messages · 2 chats" in html


def test_timer_expiries_collapse_into_one_footer_line():
    rows = [_row(1, 1, text="real"),
            _row(3, 5, title="Ad Bot", sender="Ad Bot", text="BUY NOW", reason="expired")]
    html = ud.list_html(rows, now=_NOW)
    assert "BUY NOW" not in html
    assert "1 expired on a timer — Ad Bot" in html
    assert "1 messages · 1 chats" in html


def test_a_dash_title_and_saved_messages_get_real_names():
    rows = [_row(5, 1, title="-"), _row(7, 2, title="me", room_type="private")]
    html = ud.list_html(rows, owner="7", now=_NOW)
    assert "<b>Unnamed chat 5</b>" in html
    assert "<b>Saved Messages</b>" in html


def test_the_list_escapes_what_people_wrote():
    html = ud.list_html([_row(1, 1, title="<A&B>", text="<script>x</script>")], now=_NOW)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<b>&lt;A&amp;B&gt;</b>" in html


def test_the_list_never_outgrows_one_telegram_message():
    rows = [_row(c, 1, title=f"chat{c}", text="x" * 300) for c in range(200)]
    html = ud.list_html(rows, now=_NOW)
    assert len(html) < 4096
    assert "… and " in html  # the overflow is counted, not silently cut


def test_deletion_time_is_shown_in_local_time():
    local = _NOW.astimezone()
    stamp = _NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert ud._when(stamp, now=_NOW).endswith(local.strftime("%H:%M"))
    assert ud._when(stamp, now=_NOW).startswith("today")
    assert ud._when("2026-12-11T12:00:00Z", now=_NOW + timedelta(hours=1)).startswith(
        ("yesterday", "today"))
    assert ud._when("not a date") == ""


def test_sent_epoch_reads_both_catalog_spellings():
    assert ud.sent_epoch("1767225600") == SENT_TS
    assert ud.sent_epoch(SENT) == SENT_TS
    assert ud.sent_epoch("last tuesday") is None


async def test_one_missing_message_is_an_ordinary_deletion(cfg, store):
    _seed(store, range(10, 30))
    client = _Client(present=range(11, 30))
    rep = await ud.sweep_chat(client, store, 5, days=3650, per_chat=300,
                              now=SENT_TS + 3600, entity=object())
    assert (rep["deleted"], rep["expired"], rep["wiped"]) == (1, 0, 0)
    row = store.get_message_by_ref(5, 10)
    assert row["deleted"] is True
    assert row["deleted_reason"] is None
    assert sorted(client.asked[0]) == list(range(10, 30))


async def test_a_chat_whose_rows_all_vanished_is_a_wipe(cfg, store):
    _seed(store, (1, 2, 3))
    client = _Client(present=())
    rep = await ud.sweep_chat(client, store, 5, days=3650, now=SENT_TS + 3600,
                              entity=object())
    assert rep["wiped"] == 3
    assert store.get_message_by_ref(5, 2)["deleted_reason"] == ud.REASON_WIPED


async def test_a_whole_day_later_is_a_timer_not_a_person(cfg, store):
    _seed(store, (40, 41, 42))
    client = _Client(present=(40, 41))
    rep = await ud.sweep_chat(client, store, 5, days=3650, now=SENT_TS + 3 * DAY,
                              entity=object())
    assert rep["expired"] == 1
    assert store.get_message_by_ref(5, 42)["deleted_reason"] == ud.REASON_EXPIRED


async def test_a_peer_that_does_not_resolve_marks_nothing(cfg, store):
    """Regression: an unresolvable peer was read as "chat gone", so every new
    message of a business chat was recorded deleted at the next sweep."""
    _seed(store, (1, 2))
    client = _Client(present=(), entity=None)
    rep = await ud.sweep_chat(client, store, 5, days=3650, now=SENT_TS + 3600)
    assert rep["unresolved"] is True and rep["chat_gone"] is False
    assert rep["deleted"] == 0
    assert not store.get_message_by_ref(5, 1)["deleted"]
    assert not store.get_message_by_ref(5, 2)["deleted"]


async def test_business_rows_are_left_to_the_business_catcher(cfg, store):
    _seed(store, (1, 2), kind="business")
    client = _Client(present=(), entity=object())
    rep = await ud.sweep_chat(client, store, 5, days=3650, now=SENT_TS + 3600,
                              entity=object())
    assert rep["checked"] == 0 and rep["deleted"] == 0
    assert not store.get_message_by_ref(5, 1)["deleted"]


async def test_dry_run_records_nothing(cfg, store):
    _seed(store, (7, 8, 9))
    client = _Client(present=(7,))
    rep = await ud.sweep_chat(client, store, 5, days=3650, now=SENT_TS + 3600,
                              dry_run=True, entity=object())
    assert rep["deleted"] == 2
    assert store.get_message_by_ref(5, 8)["deleted"] is False


async def test_a_chat_beyond_the_window_is_not_asked_about(cfg, store):
    _seed(store, (60, 61), date="2020-01-01T00:00:00+00:00")
    client = _Client(present=())
    rep = await ud.sweep_chat(client, store, 5, days=14, now=SENT_TS, entity=object())
    assert rep["checked"] == 0
    assert client.asked == []


def test_quiet_reasons_drop_rows_from_the_alert(cfg):
    ud.set_quiet(ud.REASON_WIPED, True)
    wiped = {"rows": [{"chat_id": 1, "title": "Ada", "deleted": 3, "expired": 0, "wiped": 3}]}
    assert ud.announceable(wiped) == []
    ud.set_quiet(ud.REASON_EXPIRED, True)
    timer = {"rows": [{"chat_id": 1, "title": "Ada", "deleted": 2, "expired": 2, "wiped": 0}]}
    assert ud.announceable(timer) == []


def test_alert_names_the_chats_and_the_next_step(cfg):
    ud.set_quiet(ud.REASON_EXPIRED, False)
    ud.set_quiet(ud.REASON_WIPED, False)
    rows = ud.announceable({"rows": [
        {"chat_id": 1, "title": "Ada", "deleted": 2, "expired": 0, "wiped": 0},
        {"chat_id": 2, "title": "Grace", "deleted": 1, "expired": 1, "wiped": 0},
    ]})
    text = ud.alert_text(rows)
    assert text.startswith("🗑 Deleted: 3 · chats: 2")
    assert "Ada — 2" in text
    assert "Grace — 1 (1 expired)" in text
    assert text.rstrip().endswith("Full list: navig telegram deletions deleted")


def test_deleted_rows_shows_every_kind_newest_first(store):
    store.upsert_room(9, type="user", title="Biz")
    store.upsert_message(9, 1, text="x", kind="business", date=SENT)
    store.mark_message_deleted(9, 1)
    _seed(store, (2,))
    store.mark_message_deleted(5, 2)
    # A deletion is a fact about the chat; the business catcher's own rows must not
    # crowd the record out, and its filtered view stays available at `business deleted`.
    assert [r["message_id"] for r in ud.deleted_rows(store)] == [2, 1]
    assert store.count_deleted() == 2
    assert store.count_deleted(chat_id=9) == 1


async def test_live_event_marks_the_row_and_dms_only_in_instant_mode(cfg, store):
    _seed(store, (70,))
    client = _Client(present=(70,), entity=object())
    stats = {"events": 0, "marked": 0, "sweeps": 0, "deleted": 0, "unattributed": 0,
             "unresolved": 0}
    ud.set_mode("digest")
    await ud._mark_live(client, store, 5, [70], stats)
    assert store.get_message_by_ref(5, 70)["deleted"] is True
    assert client.sent == []

    store.upsert_message(5, 70, text="again", kind="text", date=SENT)
    ud.set_mode("instant")
    await ud._mark_live(client, store, 5, [70], stats)
    assert client.sent and client.sent[0][0] == "me"
    assert "1 deleted in Ada" in client.sent[0][1]


async def test_watch_reconciles_once_then_stops(cfg, store):
    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _seed(store, (80, 81), date=recent)
    client = _Client(present=(80,), entity=object())
    stats = await ud.watch(client, store, interval=15, seconds=0)
    assert stats["sweeps"] == 1
    assert stats["deleted"] == 1
    assert store.get_message_by_ref(5, 81)["deleted"] is True
    assert client.handlers == []


# ── Buttons on the alert (the card used to be plain text with a CLI hint) ─────


async def test_the_bot_alert_carries_list_delete_and_stop_buttons(cfg, store, monkeypatch):
    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _seed(store, (90, 91), date=recent)
    ud.set_mode("digest")
    await ud.sweep(_Client(present=(90,), entity=object()), store)
    payload = bot.calls[0][1]
    rows = payload["reply_markup"]["inline_keyboard"]
    data = [b["callback_data"] for row in rows for b in row]
    assert data == ["tgdel:list", "tgdel:del", "tgdel:off"]
    # The off switch is on its own row; the CLI pointer is gone from a card with buttons.
    assert len(rows[1]) == 1
    assert ud.next_hint() not in payload["text"]


async def test_an_account_route_gets_the_text_hint_instead_of_buttons(cfg, monkeypatch):
    ud.set_target_chat("me")
    client = _Client(present=())
    await ud.deliver(client, "🗑 x", keyboard=ud.alert_keyboard())
    assert client.sent == [("me", f"🗑 x\n{ud.next_hint()}")]


async def test_delete_button_removes_only_the_card(cfg):
    bot = _Bot()
    toast = await ud.handle_callback(bot, "tgdel:del", 4242, 77, 1)
    assert bot.calls == [("deleteMessage", {"chat_id": 4242, "message_id": 77})]
    assert toast  # a real toast, not the generic "Done"


async def test_stop_button_keeps_the_record_and_says_how_to_undo(cfg):
    ud.set_mode("digest")
    bot = _Bot()
    toast = await ud.handle_callback(bot, "tgdel:off", 4242, 77, 1)
    assert ud.mode() == "record"
    assert ud.record_enabled()
    note = bot.calls[0][1]["text"]
    assert "navig telegram deletions mode digest" in note
    assert toast


async def test_list_button_posts_the_recent_deletions(cfg, store, monkeypatch):
    import navig.telegram.accounts as accounts

    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _seed(store, (90, 91), date=recent)
    await ud.sweep(_Client(present=(90,), entity=object()), store)
    monkeypatch.setattr(accounts, "resolve", lambda *a, **k: object())
    monkeypatch.setattr(accounts, "catalog", lambda acct: store)
    bot = _Bot()
    toast = await ud.handle_callback(bot, "tgdel:list", 4242, 77, 1)
    method, payload = bot.calls[0]
    assert method == "sendMessage" and payload["chat_id"] == 4242
    assert "m91" in payload["text"] and "m90" not in payload["text"]
    assert "1" in toast


def test_the_messaging_extension_owns_the_alert_buttons():
    from navig.gateway.channels import telegram_extensions as ext

    assert ext.extension_for_callback("tgdel:list") == "messaging"


class _Chat(_Bot):
    """The bot channel as a slash handler sees it: ``_api_call`` plus ``send_message``."""

    def __init__(self, ok=True):
        super().__init__(ok)
        self.said: list[str] = []

    async def send_message(self, chat_id, text, parse_mode=None):
        self.said.append(text)


async def _deleted_cmd(chat, text, *, is_group=False):
    from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

    await TelegramCommandsMixin._handle_deleted(chat, chat_id=4242, text=text, is_group=is_group)


async def test_deleted_command_sends_the_formatted_list(cfg, store, monkeypatch):
    import navig.telegram.accounts as accounts

    recent = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    _seed(store, (90, 91, 92), date=recent)
    await ud.sweep(_Client(present=(), entity=object()), store)
    monkeypatch.setattr(accounts, "resolve", lambda *a, **k: object())
    monkeypatch.setattr(accounts, "catalog", lambda acct: store)
    chat = _Chat()
    await _deleted_cmd(chat, "/deleted 2")
    method, payload = chat.calls[0]
    assert method == "sendMessage" and payload["parse_mode"] == "HTML"
    assert "<b>Ada</b>" in payload["text"]
    assert "2 messages" in payload["text"]      # the count argument caps the rows
    assert not chat.said


async def test_deleted_command_never_reads_the_list_into_a_group(cfg, monkeypatch):
    import navig.telegram.accounts as accounts

    monkeypatch.setattr(accounts, "catalog", lambda acct: pytest.fail("read in a group"))
    chat = _Chat()
    await _deleted_cmd(chat, "/deleted", is_group=True)
    assert chat.calls == [] and "private chat" in chat.said[0]


async def test_a_refused_rich_list_is_resent_plain(cfg):
    class _NoHtml(_Bot):
        async def _api_call(self, method, data=None):
            self.calls.append((method, dict(data or {})))
            return None if (data or {}).get("parse_mode") else {"message_id": 2}

    bot = _NoHtml()
    rows = [{"chat_id": 5, "room_title": "Ada", "text": "hi", "deleted_at": SENT}]
    assert await ud.send_list(bot, 4242, rows)
    assert [c[1].get("parse_mode") for c in bot.calls] == ["HTML", None]


async def test_an_alert_is_filed_in_the_feed_without_the_deleted_words(cfg, store, monkeypatch):
    from navig.notify import feed

    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    _seed(store, (90, 91))
    await ud.sweep(_Client(present=(90,), entity=object()), store)
    report = {"chats": [{"chat_id": 5, "title": "Ada", "type": "user", "loud": 1,
                         "loud_ids": [91]}]}
    monkeypatch.setattr(ud, "announceable", lambda r: r["chats"])
    out = await ud.notify(_Client(present=()), report, store)
    assert out["sent"] and out["via"] == "bot" and out.get("feed_id")
    item = feed.get(out["feed_id"])
    assert item["type"] == ud.FEED_TYPE and "Ada" in (item["title"] + item["body"])
    assert "m91" not in item["title"] + item["body"]     # the Feed copy never quotes
    assert "m91" in bot.calls[0][1]["text"]               # the Telegram alert does


async def test_switched_off_in_navig_os_is_filed_not_sent(cfg, monkeypatch):
    from navig.notify import feed, prefs

    prefs.set_cell(ud.FEED_TYPE, "telegram", False)
    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    out = await ud.filed(_Client(present=()), "🗑 Deleted: 1", summary="🗑 Deleted: 1")
    assert out["sent"] is False and bot.calls == []
    assert out["switched_off"] is True                    # on purpose, not a failure
    assert feed.get(out["feed_id"])["title"] == "🗑 Deleted: 1"
    level, text = ud.notify_outcome(out)
    assert level == "info" and "NAVIG OS" in text


@pytest.mark.parametrize("note, expected", [
    (None, None),
    ({}, None),
    ({"sent": False, "reason": "only quiet reasons"}, None),
    ({"sent": False, "reason": "mode is record"}, None),
    ({"sent": True, "via": "bot"}, ("success", "alert sent to the navig bot (your DM)")),
    ({"sent": True, "via": "saved"}, ("success", "alert sent to Saved Messages")),
    ({"sent": False, "reason": "Forbidden: bot was blocked", "feed_id": "f1"},
     ("warning", "alert not sent: Forbidden: bot was blocked · kept in the NAVIG OS Feed")),
    ({"sent": False, "reason": ""}, ("warning", "alert not sent: unknown reason")),
])
def test_a_scan_says_when_its_alert_failed(note, expected):
    """A cron scan printed nothing on a failed alert: a broken bot looked like a quiet day."""
    assert ud.notify_outcome(note) == expected


async def test_a_broken_feed_never_costs_the_alert(cfg, monkeypatch):
    import navig.notify.publish as publish

    async def boom(*a, **k):
        raise RuntimeError("feed down")

    monkeypatch.setattr(publish, "publish", boom)
    bot = _Bot()
    monkeypatch.setattr(ud, "_bot_channel", lambda: bot)
    out = await ud.filed(_Client(present=()), "🗑 Deleted: 1")
    assert out["sent"] and len(bot.calls) == 1
