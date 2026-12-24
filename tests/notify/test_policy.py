"""Per-source policy, the operator's clock, the digest and the record of each decision.

Everything runs on a disposable store with an intercepted transport.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone

import pytest

from navig.notify import clock, digest, feed, policy, prefs, sources, telegram_routes
from navig.notify.router import NotificationRouter


class Wire:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.refuse: set = set()
        self.raises: Exception | None = None
        self.n = 0

    def call(self, method, payload):
        assert method == "sendMessage"
        if self.raises:
            raise self.raises
        if payload["chat_id"] in self.refuse:
            return {"ok": False, "description": "Forbidden: bot was kicked"}
        self.n += 1
        self.sent.append(payload)
        return {"ok": True, "result": {"message_id": self.n, "chat": {"id": payload["chat_id"], "type": "private"}}}


DM = 1


@pytest.fixture
def wire(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.gateway import notifications
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", False)
    store.init_db()
    assert str(store._db_path()).startswith(str(tmp_path))
    monkeypatch.setattr(clock, "_profile", lambda: "")
    telegram_routes._last_failure_note.clear()
    w = Wire()
    monkeypatch.setattr(telegram_routes, "_call", w.call)

    class _NM:
        def get_channel(self, _name):
            return None

    monkeypatch.setattr(notifications, "get_notification_manager", lambda: _NM())

    def _dm(text, chat_id=None, silent=False, keyboard=None, card=None, **_kw):
        if card is not None:
            return False  # an old Bot API server: the classic body is the one that counts
        return telegram_routes.send(int(chat_id or DM), text, silent=silent, keyboard=keyboard).ok

    monkeypatch.setattr("navig.messaging.notify_operator.notify_operator", _dm)
    return w


def send(type_key, title, body="", **kw):
    return asyncio.run(NotificationRouter().dispatch(type_key, title, body, **kw))


def outcome(result):
    return result["telegram"]["outcome"], result["telegram"].get("rule", "")


# ── precedence ───────────────────────────────────────────────────────────────


def test_a_pause_keeps_the_record_and_does_not_replay_on_resume(wire):
    policy.set_policy("sale", {"paused_until": policy.FOREVER})
    out = send("sale", "Sale 1")
    assert outcome(out) == ("suppressed", "paused")
    assert feed.get(out["feed_id"])["title"] == "Sale 1"
    policy.set_policy("sale", {"paused_until": None})
    assert wire.sent == [], "resuming never floods the chat with what was missed"
    assert outcome(send("sale", "Sale 2"))[0] == "accepted"


def test_an_expired_pause_is_no_pause(wire):
    policy.set_policy("sale", {"paused_until": time.time() - 1})
    assert policy.get("sale")["is_default"]
    assert outcome(send("sale", "Sale"))[0] == "accepted"


def test_master_beats_everything_and_the_matrix_cell_beats_the_policy(wire):
    prefs.set_setting("master_enabled", False)
    assert outcome(send("sale", "a")) == ("suppressed", "master")
    prefs.set_setting("master_enabled", True)
    prefs.set_cell("sale", "telegram", False)
    assert outcome(send("sale", "b")) == ("not_routed", "channel")
    assert wire.sent == []


def test_minimum_priority(wire):
    policy.set_policy("sale", {"min_priority": "high"})
    assert outcome(send("sale", "a", priority="normal")) == ("suppressed", "min_priority")
    assert outcome(send("sale", "b", priority="high"))[0] == "accepted"


def test_only_changes_ignores_dates_but_not_numbers(wire):
    policy.set_policy("sale", {"only_changes": True})
    assert outcome(send("sale", "Preflight 2026-12-01 08:00", "2 waiting"))[0] == "accepted"
    assert outcome(send("sale", "Preflight 2026-12-02 08:01", "2 waiting")) == ("suppressed", "only_changes")
    assert outcome(send("sale", "Preflight 2026-12-03 08:00", "3 waiting"))[0] == "accepted"


def test_a_message_telegram_refused_does_not_count_as_the_last_one_seen(wire):
    policy.set_policy("sale", {"only_changes": True})
    wire.refuse.add(DM)
    assert outcome(send("sale", "Waiting 2026-12-01"))[0] == "failed"
    wire.refuse.clear()
    assert outcome(send("sale", "Waiting 2026-12-02"))[0] == "accepted"


def test_cooldown_lets_critical_through(wire):
    policy.set_policy("sale", {"cooldown_minutes": 60})
    assert outcome(send("sale", "a"))[0] == "accepted"
    assert outcome(send("sale", "b")) == ("suppressed", "cooldown")
    assert outcome(send("sale", "c", priority="critical"))[0] == "accepted"


def test_quiet_hours_hold_normal_and_pass_critical(wire, monkeypatch):
    monkeypatch.setattr(clock, "quiet_active", lambda *_a: True)
    assert outcome(send("sale", "a")) == ("suppressed", "quiet_hours")
    out = send("sale", "b", priority="critical")
    assert outcome(out)[0] == "accepted"


def test_an_unknown_type_is_kept_while_a_muted_one_stays_muted(wire):
    out = send("not_a_type", "orphan")
    assert [c["channel"] for c in out["channels"]] == ["deck"]
    assert feed.get(out["feed_id"])["read"] is False, "an unregistered type still rings the bell"
    for ch in prefs.enabled_channels("sale"):
        prefs.set_cell("sale", ch, False)
    muted = send("sale", "quiet by choice")
    assert muted["channels"] == [] and wire.sent == []
    assert feed.get(muted["feed_id"])["read"] is True


def test_a_timeout_is_unknown_not_failed(wire):
    class ReadTimeout(Exception):
        pass

    wire.raises = ReadTimeout("read timed out")
    assert outcome(send("sale", "a")) == ("unknown", "timeout")


def test_policy_validation(wire):
    for bad in (
        {"delivery": "weekly"}, {"cooldown_minutes": -1}, {"paused_until": True}, {"nope": 1}, {"min_priority": "x"},
    ):
        with pytest.raises(ValueError):
            policy.set_policy("sale", bad)
    with pytest.raises(ValueError):
        policy.set_policy("mail_otp", {"delivery": "digest"})
    with pytest.raises(ValueError):
        policy.set_policy("not_a_type", {"only_changes": True})
    assert policy.get("sale")["is_default"]


def test_two_apps_editing_different_fields_both_win(wire):
    edits = [{"only_changes": True}, {"cooldown_minutes": 5}, {"min_priority": "high"}] * 4
    threads = [threading.Thread(target=policy.set_policy, args=("sale", e)) for e in edits]
    [t.start() for t in threads]
    [t.join() for t in threads]
    p = policy.get("sale")
    assert (p["only_changes"], p["cooldown_minutes"], p["min_priority"]) == (True, 5, "high")


# ── the operator's clock ─────────────────────────────────────────────────────


def _utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def _settings(start, end):
    return {"quiet_hours_enabled": True, "quiet_hours_start": start, "quiet_hours_end": end}


@pytest.mark.parametrize(
    ("start", "end", "at", "quiet"),
    [
        (23, 7, _utc(2026, 1, 10, 21, 59), False),  # 22:59 in Paris, on a UTC server
        (23, 7, _utc(2026, 1, 10, 22, 0), True),  # 23:00
        (23, 7, _utc(2026, 1, 11, 5, 59), True),  # 06:59
        (23, 7, _utc(2026, 1, 11, 6, 0), False),  # 07:00
        (13, 15, _utc(2026, 7, 1, 11, 0), True),  # 13:00, summer offset
        (13, 15, _utc(2026, 7, 1, 13, 0), False),  # 15:00
        (8, 8, _utc(2026, 7, 1, 6, 0), False),  # equal times are not a whole day
        # 2026-03-29: 02:00 → 03:00 does not exist; 2026-10-25: 02:00-03:00 happens twice.
        (2, 3, _utc(2026, 3, 29, 1, 0), False),
        (2, 3, _utc(2026, 10, 25, 0, 30), True),
        (2, 3, _utc(2026, 10, 25, 1, 30), True),
        (2, 3, _utc(2026, 10, 25, 2, 0), False),
    ],
)
def test_quiet_hours_follow_paris_on_a_utc_brain(wire, start, end, at, quiet):
    prefs.set_setting("timezone", "Europe/Paris")
    assert clock.quiet_active(_settings(start, end), at) is quiet


def test_quiet_state_names_the_zone_and_the_next_change(wire, monkeypatch):
    prefs.set_setting("timezone", "Europe/Paris")
    monkeypatch.setattr(clock, "_utc_now", lambda: _utc(2026, 10, 24, 22, 0))  # 00:00, clocks go back at 03:00
    state = clock.quiet_state(_settings(23, 7))
    assert (state["timezone"], state["timezone_source"], state["active"]) == ("Europe/Paris", "setting", True)
    assert state["next_change"] == "2026-10-25T07:00:00+01:00"
    assert "critical" in state["exceptions"]


def test_timezone_falls_back_to_the_profile_and_rejects_nonsense(wire, monkeypatch):
    monkeypatch.setattr(clock, "_profile", lambda: "Europe/Paris")
    assert clock.zone().source == "profile"
    with pytest.raises(ValueError):
        prefs.set_setting("timezone", "Mars/Base")
    prefs.set_setting("timezone", "Asia/Tokyo")
    assert (clock.zone().name, clock.zone().source) == ("Asia/Tokyo", "setting")


def test_a_skipped_time_still_lands_on_a_real_instant(wire):
    prefs.set_setting("timezone", "Europe/Paris")
    at = clock.next_at("02:30", after=_utc(2026, 3, 28, 23, 0))
    assert at is not None and at.astimezone(timezone.utc) == _utc(2026, 3, 29, 1, 30)


def test_briefings_follow_the_operator_and_a_zone_change_replays_nothing(wire, monkeypatch):
    from navig.notify import scheduler

    monkeypatch.setattr(clock, "_utc_now", lambda: _utc(2026, 7, 1, 6, 0))
    prefs.set_setting("timezone", "Europe/Paris")
    now, name = scheduler._local_now()
    assert (now, name) == (datetime(2026, 7, 1, 8, 0), "Europe/Paris")
    prefs.set_setting("timezone", "Asia/Tokyo")
    assert scheduler._local_now()[1] != name, "the loop re-seeds its window on this"


# ── digest ───────────────────────────────────────────────────────────────────


@pytest.fixture
def digest_day(wire, monkeypatch):
    prefs.set_setting("timezone", "Europe/Paris")
    prefs.set_setting("digest_time", "08:30")
    policy.set_policy("sale", {"delivery": "digest"})
    day = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    return day.timestamp()


def test_the_digest_sends_once_and_marks_its_rows(wire, digest_day):
    ids = [send("sale", f"Sale {i}")["feed_id"] for i in range(3)]
    assert wire.sent == []
    assert digest.flush(digest_day - 8 * 3600) == 0, "before the hour"
    assert digest.flush(digest_day) == 1
    assert digest.flush(digest_day + 60) == 0
    text = wire.sent[0]["text"]
    assert len(wire.sent) == 1 and "3 updates" in text and "Sale 2" in text
    assert {policy.outcome_of(feed.get(i)["data"])[0] for i in ids} == {"accepted"}
    assert digest.flush(digest_day + 86400) == 0, "nothing new, no empty digest"


def test_a_refused_digest_is_retried_and_not_duplicated(wire, digest_day):
    send("sale", "Sale")
    wire.refuse.add(DM)
    assert digest.flush(digest_day) == 0
    wire.refuse.clear()
    assert digest.flush(digest_day + 60) == 0, "not hammered"
    assert digest.flush(digest_day + digest._RETRY_S + 1) == 1
    assert len(wire.sent) == 1


@pytest.mark.parametrize("turn_off", ["pause", "cell", "master"])
def test_the_digest_rechecks_the_policy_when_it_sends(wire, digest_day, turn_off):
    send("sale", "Sale")
    if turn_off == "pause":
        policy.set_policy("sale", {"paused_until": policy.FOREVER})
    elif turn_off == "cell":
        prefs.set_cell("sale", "telegram", False)
    else:
        prefs.set_setting("master_enabled", False)
    assert digest.flush(digest_day) == 0 and wire.sent == []


# ── destinations ─────────────────────────────────────────────────────────────


def test_a_topic_route_reaches_the_topic(wire):
    telegram_routes.set_route("sale", -100123, "Ops", 7)
    assert outcome(send("sale", "a"))[0] == "accepted"
    assert (wire.sent[0]["chat_id"], wire.sent[0]["message_thread_id"]) == (-100123, 7)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("https://t.me/c/123/7", ("-100123", 7)), ("t.me/c/123/7/99", ("-100123", 7)),
        ("-100123/7", ("-100123", 7)), ("@ops/7", ("@ops", 7)), ("@ops", ("@ops", None)),
    ],
)
def test_topic_links(raw, want):
    assert telegram_routes._split_topic(raw) == want


def test_private_text_never_falls_back_to_another_chat(wire):
    telegram_routes.set_route("mail_otp", -100123, "Codes")
    wire.refuse.add(-100123)
    out = send("mail_otp", "Code for Example", "secret 123456")
    assert outcome(out)[0] == "failed"
    assert len(wire.sent) == 1, "the DM learns that something waits, not what it says"
    assert "123456" not in wire.sent[0]["text"] and "Example" not in wire.sent[0]["text"]


def test_an_ordinary_message_falls_back_and_the_record_says_so(wire):
    telegram_routes.set_route("sale", -100123, "Money")
    wire.refuse.add(-100123)
    out = send("sale", "Sale")
    assert out["telegram"]["outcome"] == "accepted" and out["telegram"]["fallback"] is True


# ── what the pages show ──────────────────────────────────────────────────────


def test_counts_separate_recorded_from_accepted(wire):
    send("sale", "a")
    policy.set_policy("sale", {"paused_until": policy.FOREVER})
    send("sale", "b")
    feed.append("sale", "old row without a record")
    row = feed.stats()["by_type"][0]
    assert row["count"] == 3
    assert row["telegram"] == {"accepted": 1, "failed": 0, "suppressed": 1, "unknown": 1, "not_routed": 0}


def test_explain_repeats_the_recorded_decision_not_todays_settings(wire):
    policy.set_policy("sale", {"paused_until": policy.FOREVER})
    fid = send("sale", "a")["feed_id"]
    policy.set_policy("sale", None)
    out = sources.explain(fid)
    assert out["recorded_decision"] is True
    assert out["steps"][-1]["rule"] == "paused" and out["steps"][-1]["result"] == "held"
    assert next(c for c in out["channels"] if c["channel"] == "telegram")["outcome"] == "suppressed"
    old = feed.append("sale", "older", data={"delivered": [{"channel": "telegram", "ok": True}]})
    assert sources.explain(old["id"])["recorded_decision"] is False
    assert sources.explain("nope") is None


def test_every_source_previews_and_nothing_is_sent_or_recorded(wire):
    for s in sources.all_sources()["sources"]:
        out = sources.preview(s["type"])
        assert out["html"] and "<" not in out["text"], s["type"]
        assert all(len(b) <= 40 for row in out["buttons"] for b in row)
    assert wire.sent == [] and feed.list_items() == []


def test_every_registered_type_has_its_own_sample():
    from navig.notify.preview_samples import SAMPLES
    from navig.notify.types import NOTIFICATION_TYPES

    # system_alert previews a real incident card instead of a text sample
    keys = {t["key"] for t in NOTIFICATION_TYPES} - {"system_alert"}
    assert keys - set(SAMPLES) == set(), "add a made-up sample to preview_samples.py"
    assert set(SAMPLES) - keys == set(), "sample for a type that no longer exists"


def test_a_store_without_policies_is_all_defaults(wire):
    assert policy.all_set() == {}
    from navig.notify import store

    with store.conn() as c:
        c.execute("INSERT INTO notify_settings VALUES ('policy:sale', '{broken')")
    assert policy.get("sale")["is_default"], "an unreadable policy means deliver"
    assert json.dumps(policy.get("sale"))
