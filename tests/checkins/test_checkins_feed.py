"""The weigh-in is a NAVIG message, and it can be answered without Telegram.

The scheduled prompt is recorded in the Feed (with a "Log weight" action); with
Telegram switched off for `weigh_in` it is not sent at all and the question waits
in NAVIG OS; `POST /api/deck/health/weigh-in` answers it with the same rules as a
Telegram reply, and takes the outstanding Telegram prompt.
"""

from __future__ import annotations

import pytest

from .conftest import CHAT, at


@pytest.fixture
def feed_env(ci_env, monkeypatch):
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    assert "data" in str(store._db_path()) and "notify.db" in str(store._db_path())
    store.init_db()
    from navig.notify import feed, prefs

    return feed, prefs


@pytest.mark.asyncio
async def test_the_weigh_prompt_is_filed_in_the_feed_with_its_action(ci_env, tg, feed_env):
    from navig.checkins import engine

    feed, _prefs = feed_env
    out = await engine.run_scheduled("weigh", CHAT, None, None, send=tg, now=at(2026, 10, 8, 8, 10))
    assert "weigh-in sent" in out and len(tg.sent()) == 1
    (item,) = feed.list_items()
    assert item["type"] == "weigh_in" and item["grp"] == "Health"
    (action,) = item["data"]["actions"]
    assert action["route"] == "/health/weigh-in" and action["input"] == "number"
    assert action["body"] == {"day": "2026-10-08"}


@pytest.mark.asyncio
async def test_with_telegram_off_the_question_waits_in_the_feed(ci_env, tg, feed_env):
    from navig.checkins import engine
    from navig.spaces import body_metrics as bm

    feed, prefs = feed_env
    prefs.set_cell("weigh_in", "telegram", False)
    out = await engine.run_scheduled("weigh", CHAT, None, None, send=tg, now=at(2026, 10, 8, 8, 10))
    assert "weigh-in sent" in out
    assert tg.sent() == []  # nothing went to Telegram
    assert bm.weigh_asked_on(CHAT) == "2026-10-08"  # still asked once a day
    assert len(feed.list_items()) == 1


@pytest.mark.asyncio
async def test_a_refused_send_retries_onto_the_same_feed_row(ci_env, tg, feed_env):
    from navig.checkins import engine

    feed, _prefs = feed_env
    tg.reject.add("sendMessage")
    with pytest.raises(engine.SendFailed):
        await engine.run_scheduled("weigh", CHAT, None, None, send=tg, now=at(2026, 10, 8, 8, 10))
    tg.reject.clear()
    out = await engine.run_scheduled("weigh", CHAT, None, None, send=tg, now=at(2026, 10, 8, 8, 20))
    assert "weigh-in sent" in out
    assert len(feed.list_items()) == 1


# ── POST /api/deck/health/weigh-in ───────────────────────────────────────────


@pytest.fixture
def client_env(ci_env, feed_env, monkeypatch):
    from navig.gateway.deck.routes import weigh

    monkeypatch.setattr(weigh, "_operator_chat", lambda: CHAT)
    deleted: list[tuple[int, int]] = []

    async def _dismiss(chat, mid):
        deleted.append((chat, mid))

    monkeypatch.setattr(weigh, "_dismiss_telegram_prompt", _dismiss)
    return weigh, deleted


async def _post(handler, body):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    app = web.Application()
    app.router.add_post("/api/deck/health/weigh-in", handler)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/deck/health/weigh-in", json=body)
        return resp.status, await resp.json()


@pytest.mark.asyncio
async def test_a_weight_logged_from_navig_os_lands_in_metrics_and_takes_the_prompt(ci_env, tg, client_env, feed_env):
    from navig.checkins import engine
    from navig.spaces import body_metrics as bm

    weigh, deleted = client_env
    await engine.run_scheduled("weigh", CHAT, None, None, send=tg, now=at(2026, 10, 8, 8, 10))
    status, body = await _post(weigh.handle_health_weigh_in, {"value": "81,4", "day": "2026-10-08"})
    assert status == 200 and body["data"]["value"] == 81.4
    assert "81.4" in ci_env["metrics"].read_text(encoding="utf-8")
    assert bm.pending_prompt(CHAT) is None  # the Telegram question is answered
    assert deleted == [(CHAT, tg.next_id)]  # ...and its reply box removed
    feed, _ = feed_env
    assert any("81.4" in i["title"] for i in feed.list_items())


@pytest.mark.asyncio
async def test_unreadable_and_implausible_weights_are_refused_like_on_telegram(ci_env, client_env):
    from navig.spaces import body_metrics as bm

    weigh, _ = client_env
    status, body = await _post(weigh.handle_health_weigh_in, {"value": "heavy"})
    assert status == 400 and body["ok"] is False
    status, _ = await _post(weigh.handle_health_weigh_in, {"value": 5})
    assert status == 400  # out of range
    bm.upsert(ci_env["metrics"], "2026-10-07", {"weight_kg": "80"})
    status, body = await _post(weigh.handle_health_weigh_in, {"value": 95, "day": "2026-10-08"})
    assert status == 409 and body["needs_confirm"] is True
    status, _ = await _post(weigh.handle_health_weigh_in, {"value": 95, "day": "2026-10-08"})
    assert status == 200  # the same value twice counts, as on Telegram
    status, _ = await _post(weigh.handle_health_weigh_in, {"value": 80, "day": "8 Oct"})
    assert status == 400
