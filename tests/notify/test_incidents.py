"""One host incident is one conversation, not one message per counter change.

The Outpost watcher re-sends its whole failure line whenever a restart counter in it
moves. Every such line has different words, so text-keyed deduplication passed all of
them: hundreds of buzzes for five services. These tests pin the incident contract with a
fake clock and an intercepted transport — nothing here can reach Telegram.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from navig.notify import incidents

HOUR = 3600.0
T0 = 1_795_000_000.0


class Wire:
    """Records what would have left the machine."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.next_id = 100
        self.fail = False
        self.edit_result: dict = {"ok": True, "result": {}}

    def call(self, method: str, payload: dict) -> dict:
        if method == "editMessageText":
            self.edits.append(payload)
            return self.edit_result
        if self.fail:
            return {"ok": False, "description": "Bad Gateway"}
        self.next_id += 1
        self.sent.append(payload)
        return {
            "ok": True,
            "result": {"message_id": self.next_id, "chat": {"id": payload["chat_id"], "type": "private"}},
        }


@pytest.fixture
def wire(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.gateway import notifications
    from navig.notify import store, telegram_routes

    monkeypatch.setattr(store, "_initialised", None)
    store.init_db()
    assert str(store._db_path()).startswith(str(tmp_path))
    w = Wire()
    monkeypatch.setattr(telegram_routes, "_call", w.call)

    class _NM:
        def get_channel(self, _name):
            return None

    monkeypatch.setattr(notifications, "get_notification_manager", lambda: _NM())

    def _dm(text, chat_id=None, silent=False, keyboard=None, card=None, **_kw):
        payload = {"chat_id": chat_id or 1, "text": text, "silent": silent}
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        data = w.call("sendMessage", payload)
        if data.get("ok"):
            from navig.telegram import send_receipts as receipts

            receipts.note(data["result"])
        return bool(data.get("ok"))

    monkeypatch.setattr("navig.messaging.notify_operator.notify_operator", _dm)
    return w


def storm(n: int, *, extra: str = "") -> str:
    units = ",".join(f"svc-{c}.service({n + i})" for i, c in enumerate("abcde"))
    return f"unit-restart-storm({units}) units-failed(x.service,y.service){extra}"


def report(body: str, at: float, title: str = "Outpost unhealthy") -> dict:
    parsed = incidents.parse_legacy(title, body)
    assert parsed is not None, body
    return asyncio.run(incidents.observe(**parsed, now=at))


def heal(at: float, host: str = "Outpost", reporter: str = "health") -> dict:
    return asyncio.run(incidents.observe(host=host, reporter=reporter, checks=[], healthy=True, now=at))


# ── the acceptance scenario ──────────────────────────────────────────────────


def test_203_varying_samples_are_one_push_and_one_recovery(wire):
    for i in range(203):
        report(storm(36 + i * 3), T0 + i * 300)
    assert len(wire.sent) == 1, "a restart counter is not a new incident"
    assert wire.edits == [], "nothing the card says changed, so nothing is edited"
    inc = incidents.recent()[0]
    assert inc["reports"] == 203
    assert inc["checks"][0]["detail"] == str(36 + 202 * 3), "the detail view has the live count"

    heal(T0 + 203 * 300)
    heal(T0 + 203 * 300 + 300)
    assert len(wire.sent) == 2, "one recovery, once"
    assert "recovered" in wire.sent[1]["text"].lower()
    assert "reply_markup" not in wire.sent[1]


def test_recovery_message_can_be_switched_off(wire):
    from navig.notify import prefs

    prefs.set_setting("recovery_notices", False)
    report(storm(36), T0)
    heal(T0 + HOUR)
    assert len(wire.sent) == 1
    assert "recovered" in wire.edits[-1]["text"].lower(), "the card itself still says so"


def test_the_card_leads_with_the_outcome_and_offers_three_actions(wire):
    report(storm(36), T0)
    msg = wire.sent[0]
    head, _, rest = msg["text"].partition("\n")
    assert "Outpost · 5 services restarting" in head
    assert "2 other checks failed" in rest and "First seen" in rest
    assert "(36)" not in msg["text"], "raw counters belong in the detail view"
    labels = [b["text"] for row in msg["reply_markup"]["inline_keyboard"] for b in row]
    assert labels == ["View checks", "Acknowledge", "Snooze 1h"]
    assert all(
        len(b["callback_data"].encode()) <= 64
        for row in msg["reply_markup"]["inline_keyboard"]
        for b in row
    )


# ── what must still get through ──────────────────────────────────────────────


def test_a_new_failing_service_pushes_again(wire):
    report(storm(36), T0)
    report(storm(40, extra=" units-failed(database.service)"), T0 + 600)
    assert len(wire.sent) == 2
    assert "database.service" in wire.sent[1]["text"]


def test_a_higher_priority_escalates(wire):
    checks = [incidents.Check("disk", detail="91%")]
    asyncio.run(incidents.observe(host="Outpost", checks=checks, now=T0))
    asyncio.run(incidents.observe(host="Outpost", checks=checks, priority="critical", now=T0 + 60))
    assert len(wire.sent) == 2


def test_edits_are_paced_and_the_last_state_still_shows(wire):
    report(storm(36), T0)
    for i in range(1, 11):  # every sample changes which checks fail, 60 s apart
        body = "units-failed(x.service)" if i % 2 else "units-failed(x.service,y.service)"
        report(body, T0 + 700 + i * 60)
    assert len(wire.edits) <= 2
    asyncio.run(incidents.tick(now=T0 + 5000))
    assert "y.service" in wire.edits[-1]["text"]


def test_partial_recovery_edits_and_stays_open(wire):
    report(storm(36), T0)
    out = report("units-failed(x.service)", T0 + HOUR)
    assert len(wire.sent) == 1
    assert out["state"] == "firing"
    assert "x.service" in wire.edits[-1]["text"]
    states = {c["name"]: c["state"] for c in incidents.get(out["id"])["checks"]}
    assert states["x.service"] == "failing" and states["y.service"] == "ok"


def test_recurrence_after_recovery_is_a_new_incident(wire):
    first = report(storm(36), T0)
    heal(T0 + HOUR)
    second = report(storm(36), T0 + 2 * HOUR)
    assert second["id"] != first["id"]
    assert len(wire.sent) == 3  # opening, recovery, opening


def test_a_flapping_child_does_not_buzz_on_every_flap(wire):
    for i in range(20):
        report("units-failed(x.service,y.service)" if i % 2 else "units-failed(x.service)", T0 + i * 300)
    assert len(wire.sent) == 2  # opening + y's first appearance


def test_a_silent_gap_from_a_watcher_without_recovery_reopens(wire):
    first = report(storm(36), T0)
    second = report(storm(900), T0 + incidents.LEGACY_GAP_S + 60)
    assert second["id"] != first["id"] and len(wire.sent) == 2
    assert incidents.get(first["id"])["state"] == "expired", "never claimed as recovered"


def test_other_host_and_other_reporter_are_separate(wire):
    report(storm(36), T0)
    report(storm(36), T0, title="Backup unhealthy")
    report("cron:mail:watch failed", T0, title="Outpost checks")
    assert len(wire.sent) == 3


# ── acknowledge / snooze ─────────────────────────────────────────────────────


def test_acknowledge_means_seen_not_fixed(wire):
    out = report(storm(36), T0)
    inc = incidents.acknowledge(out["id"], now=T0 + 60)
    assert inc["acknowledged_at"] and inc["state"] == "firing" and inc["recovered_at"] is None
    report(storm(40, extra=" units-failed(new.service)"), T0 + 900)
    assert len(wire.sent) == 2, "a new failure is still news after an acknowledgement"


def test_snooze_holds_then_reminds_once(wire):
    out = report(storm(36), T0)
    incidents.snooze(out["id"], minutes=60, now=T0 + 60)
    report(storm(40, extra=" units-failed(new.service)"), T0 + 600)
    assert len(wire.sent) == 1
    asyncio.run(incidents.tick(now=T0 + 30 * 60))
    assert len(wire.sent) == 1
    asyncio.run(incidents.tick(now=T0 + 2 * HOUR))
    asyncio.run(incidents.tick(now=T0 + 3 * HOUR))
    assert len(wire.sent) == 2
    assert "new.service" in wire.sent[1]["text"] or "3 other checks" in wire.sent[1]["text"]


def test_a_critical_escalation_breaks_a_snooze(wire):
    c = [incidents.Check("disk")]
    out = asyncio.run(incidents.observe(host="Outpost", checks=c, now=T0))
    incidents.snooze(out["id"], minutes=60, now=T0)
    asyncio.run(incidents.observe(host="Outpost", checks=c, priority="critical", now=T0 + 60))
    assert len(wire.sent) == 2


# ── transport trouble ────────────────────────────────────────────────────────


def test_a_failed_push_is_retried_not_forgotten(wire):
    wire.fail = True
    out = report(storm(36), T0)
    assert out["delivery"] == "failed" and wire.sent == []
    wire.fail = False
    report(storm(39), T0 + 600)
    assert len(wire.sent) == 1
    report(storm(42), T0 + 1200)
    assert len(wire.sent) == 1


def test_a_deleted_message_stops_edits_without_a_new_push(wire):
    report(storm(36), T0)
    wire.edit_result = {"ok": False, "description": "Bad Request: message to edit not found"}
    report(storm(99), T0 + 2000)
    n = len(wire.edits)
    report(storm(199), T0 + 4000)
    assert len(wire.edits) == n and len(wire.sent) == 1


def test_quiet_hours_hold_the_push_and_release_it_once(wire, monkeypatch):
    from navig.notify import clock, prefs

    prefs.set_setting("quiet_hours_enabled", True)
    prefs.set_setting("quiet_hours_start", 23)
    prefs.set_setting("quiet_hours_end", 7)
    prefs.set_setting("timezone", "UTC")
    from datetime import datetime, timezone

    night = datetime(2026, 11, 27, 2, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(clock, "_utc_now", lambda: datetime.fromtimestamp(frozen[0], timezone.utc))
    frozen = [night]
    out = report(storm(36), night)
    assert out["delivery"] == "held" and wire.sent == []
    frozen[0] = night + 6 * HOUR
    asyncio.run(incidents.tick(now=frozen[0]))
    asyncio.run(incidents.tick(now=frozen[0] + 60))
    assert len(wire.sent) == 1


def test_recovered_overnight_sends_nothing(wire, monkeypatch):
    """Opened and closed while held: the Feed has it, the phone never needs it."""
    from datetime import datetime, timezone

    from navig.notify import clock, prefs

    for k, v in (("quiet_hours_enabled", True), ("quiet_hours_start", 23), ("quiet_hours_end", 7), ("timezone", "UTC")):
        prefs.set_setting(k, v)
    night = datetime(2026, 11, 27, 2, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(clock, "_utc_now", lambda: datetime.fromtimestamp(night, timezone.utc))
    report(storm(36), night)
    heal(night + 600)
    monkeypatch.setattr(clock, "_utc_now", lambda: datetime.fromtimestamp(night + 7 * HOUR, timezone.utc))
    asyncio.run(incidents.tick(now=night + 7 * HOUR))
    assert wire.sent == []


def test_survives_a_restart(wire, monkeypatch):
    from navig.notify import store

    report(storm(36), T0)
    monkeypatch.setattr(store, "_initialised", None)  # a new process opens the same file
    report(storm(39), T0 + 300)
    assert len(wire.sent) == 1


def test_competing_workers_open_one_incident(wire):
    barrier = threading.Barrier(6)

    def run(i):
        barrier.wait()
        report(storm(36 + i), T0 + i)

    ts = [threading.Thread(target=run, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(wire.sent) == 1


def test_a_replayed_old_sample_does_not_rewind(wire):
    report(storm(36), T0 + 1000)
    out = report(storm(20), T0)
    assert out["delivery"] == "stale" and len(wire.sent) == 1


# ── parsing, legacy buttons, integration ─────────────────────────────────────


@pytest.mark.parametrize(
    "title, body, names",
    [
        ("Outpost unhealthy", "gateway os-server dsh-web", ["gateway", "os-server", "dsh-web"]),
        ("Outpost checks", "gateway:8789 no response;cron:habit:review overdue 26251min",
         ["gateway:8789", "cron:habit:review"]),
        ("Outpost checks", "cron:NAVIG tasks tick failed", ["cron:NAVIG tasks tick"]),
    ],
)
def test_legacy_lines_parse_to_stable_names(title, body, names):
    assert [c.name for c in incidents.parse_legacy(title, body)["checks"]] == names


@pytest.mark.parametrize(
    "title, body",
    [("Host down: web-1", "The host stopped answering."), ("Outpost unhealthy", ""),
     ("Outpost unhealthy", "It is not feeling well today.")],
)
def test_prose_is_left_to_the_ordinary_path(title, body):
    assert incidents.parse_legacy(title, body) is None


def test_dispatch_routes_the_unmodified_watcher_through_incidents(wire):
    from navig.notify import feed, router

    for n in (36, 39, 42):
        out = asyncio.run(router.dispatch("system_alert", "Outpost unhealthy", storm(n)))
        assert out.get("incident")
    assert len(wire.sent) == 1
    assert len(feed.list_items(type_key="system_alert")) == 1


def test_the_card_buttons_work_and_close_stops_edits(wire):
    from navig.telegram import cards, incident_cards

    incident_cards.register()
    out = report(storm(36), T0)
    kb = wire.sent[0]["reply_markup"]["inline_keyboard"][0]

    class Chan:
        calls: list = []

        async def _api_call(self, method, payload):
            self.calls.append((method, payload))
            return {"ok": True}

    chan = Chan()
    query = {"id": "1", "from": {"id": 1}, "message": {"message_id": 101, "chat": {"id": 1}}}
    asyncio.run(cards.dispatch(chan, query, kb[0]["callback_data"]))
    shown = [p for m, p in chan.calls if m == "editMessageText"][-1]
    assert "svc-a.service" in shown["text"] and "restart" in shown["text"].lower()
    asyncio.run(cards.dispatch(chan, query, kb[1]["callback_data"]))
    assert incidents.get(out["id"])["acknowledged_at"]
    shown = [p for m, p in chan.calls if m == "editMessageText"][-1]
    assert "not fixed yet" in shown["text"] and "✅" not in shown["text"]
    asyncio.run(cards.dispatch(chan, query, f"cd:inc:close:{out['id']}"))
    n = len(wire.edits)
    report(storm(400), T0 + 5000)
    assert len(wire.edits) == n
