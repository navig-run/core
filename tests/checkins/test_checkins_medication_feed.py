"""Medication check-ins are NAVIG messages, and a dose can be answered without
Telegram — through the same record and the same double-dose guard as the card."""

from __future__ import annotations

from datetime import datetime

import pytest

from .conftest import CHAT, PARIS


def at(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=PARIS)


@pytest.fixture
def feed(ci_env, monkeypatch):
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    assert "data" in str(store._db_path()) and "notify.db" in str(store._db_path())
    store.init_db()
    from navig.notify import feed as f
    from navig.notify import prefs

    return f, prefs


@pytest.fixture
def dose_route(ci_env, monkeypatch):
    from navig.gateway.deck.routes import dose

    monkeypatch.setattr(dose, "_operator_chat", lambda: CHAT)
    sent: list[tuple[str, dict]] = []

    def _fake_sender():
        async def _send(method, payload):
            sent.append((method, payload))
            return {"message_id": 1}

        return _send

    monkeypatch.setattr(dose, "_sender", _fake_sender)
    return dose, sent


async def _post(handler, body):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    app = web.Application()
    app.router.add_post("/api/deck/health/dose", handler)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/deck/health/dose", json=body)
        return resp.status, await resp.json()


async def test_a_pill_ask_is_filed_with_taken_and_skipped(ci_env, tg, add_pills, feed):
    from navig.checkins import engine

    add_pills()
    f, _ = feed
    await engine.run_scheduled("metformin", CHAT, "0800", None, send=tg, now=at(2026, 10, 8, 8, 0))
    assert len(tg.sent()) == 1
    (item,) = f.list_items()
    assert item["type"] == "medication" and item["grp"] == "Health"
    ids = [a["id"] for a in item["data"]["actions"]]
    assert ids == ["taken", "skipped"]
    assert item["data"]["actions"][0]["body"] == {"item": "metformin", "day": "2026-10-08", "slot": "0800", "chat": CHAT, "status": "taken"}


async def test_with_telegram_off_the_dose_question_waits_in_the_feed(ci_env, tg, add_pills, feed):
    from navig.checkins import engine, state

    add_pills()
    f, prefs = feed
    prefs.set_cell("medication", "telegram", False)
    out = await engine.run_scheduled("metformin", CHAT, "0800", None, send=tg, now=at(2026, 10, 8, 8, 0))
    assert "sent" in out and tg.sent() == []
    assert state.asked_on(CHAT, "metformin", "0800") == "2026-10-08"  # still asked once
    assert len(f.list_items()) == 1


async def test_a_dose_answered_in_navig_os_is_recorded_once(ci_env, tg, add_pills, feed, dose_route):
    from navig.checkins import engine, records

    add_pills()
    dose, _sent = dose_route
    await engine.run_scheduled("metformin", CHAT, "0800", None, send=tg, now=at(2026, 10, 8, 8, 0))
    body = {"item": "metformin", "day": "2026-10-08", "slot": "0800", "status": "taken"}
    status, res = await _post(dose.handle_health_dose, body)
    assert status == 200 and res["data"]["status"] == "taken"
    rows = records.read(ci_env["records"])
    assert records.dose_status(rows, "metformin", "2026-10-08", "0800") == records.TAKEN
    # The double-dose guard: a second "taken" is refused, never recorded.
    status, res = await _post(dose.handle_health_dose, body)
    assert status == 409 and "already taken" in res["error"]
    assert len(records.taken(records.read(ci_env["records"]), "metformin", "2026-10-08", "0800")) == 1
    # And a taken dose cannot be turned into "skipped".
    status, _ = await _post(dose.handle_health_dose, {**body, "status": "skipped"})
    assert status == 409


@pytest.mark.parametrize("body, code", [
    ({"item": "metformin", "day": "2026-10-08", "slot": "0800", "status": "double"}, 400),
    ({"item": "metformin", "day": "8 Oct", "slot": "0800", "status": "taken"}, 400),
    ({"item": "nope", "day": "2026-10-08", "slot": "0800", "status": "taken"}, 404),
])
async def test_a_bad_answer_is_refused(ci_env, add_pills, dose_route, body, code):
    from navig.checkins import records

    add_pills()
    dose, _ = dose_route
    status, _ = await _post(dose.handle_health_dose, body)
    assert status == code
    assert records.read(ci_env["records"]) == []


async def test_a_dose_slot_is_normalised_and_must_belong(ci_env, add_pills, dose_route):
    from navig.checkins import records

    add_pills()  # 08:00 and 20:00
    dose, _ = dose_route
    body = {"item": "metformin", "day": "2026-10-08", "status": "taken"}
    status, _res = await _post(dose.handle_health_dose, body)  # which dose?
    assert status == 400
    status, _res = await _post(dose.handle_health_dose, {**body, "slot": "0900"})
    assert status == 400
    assert records.read(ci_env["records"]) == []
    status, res = await _post(dose.handle_health_dose, {**body, "slot": "08:00"})
    assert status == 200 and res["data"]["slot"] == "0800"
    rows = records.read(ci_env["records"])
    assert records.dose_status(rows, "metformin", "2026-10-08", "0800") == records.TAKEN


async def test_the_only_slot_may_be_omitted(ci_env, add_pills, dose_route):
    add_pills(times="08:00")
    dose, _ = dose_route
    body = {"item": "metformin", "day": "2026-10-08", "status": "taken"}
    status, res = await _post(dose.handle_health_dose, body)
    assert status == 200 and res["data"]["slot"] == "0800"


async def test_the_answer_is_recorded_for_the_chat_that_was_asked(
    ci_env, add_pills, dose_route, monkeypatch
):
    from navig.checkins import records

    add_pills()
    dose, _ = dose_route
    asked: list[int] = []

    def _path(chat=None):
        asked.append(chat)
        return ci_env["records"]

    monkeypatch.setattr(records, "records_path", _path)
    body = {"item": "metformin", "day": "2026-10-08", "slot": "0800", "status": "taken", "chat": 777}
    status, _res = await _post(dose.handle_health_dose, body)
    assert status == 200
    assert set(asked) == {777}
