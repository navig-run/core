"""NAVIG OS and the Deck edit the same Brain: what one saves the other reads, and it is
what decides the next (simulated) Telegram send."""

from __future__ import annotations

import pytest

pytest.importorskip("aiohttp")


@pytest.fixture
def brain(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.gateway import notifications
    from navig.notify import clock, store, telegram_routes

    monkeypatch.setattr(store, "_initialised", False)
    store.init_db()
    assert str(store._db_path()).startswith(str(tmp_path))
    monkeypatch.setattr(clock, "_profile", lambda: "")
    sent: list[dict] = []

    class _NM:
        def get_channel(self, _n):
            return None

    monkeypatch.setattr(notifications, "get_notification_manager", lambda: _NM())
    monkeypatch.setattr(
        telegram_routes, "_dm",
        lambda text, chat_id, **kw: sent.append({"text": text, **kw}) or True,
    )
    monkeypatch.setattr("navig.messaging.notify_operator.notify_operator", lambda *a, **k: False)
    monkeypatch.setattr("navig.gateway.deck.routes.notify._channel_status", lambda: {"telegram": True})
    return sent


def _app():
    from aiohttp import web

    from navig.gateway.deck.routes import notify as r

    app = web.Application()
    app.router.add_get("/prefs", r.handle_notify_prefs_get)
    app.router.add_post("/prefs", r.handle_notify_prefs_post)
    app.router.add_get("/sources", r.handle_notify_sources)
    app.router.add_post("/policy", r.handle_notify_policy)
    app.router.add_get("/explain/{feed_id}", r.handle_notify_explain)
    app.router.add_post("/preview", r.handle_notify_preview)
    app.router.add_get("/incidents", r.handle_notify_incidents)
    app.router.add_post("/incidents/{id}", r.handle_notify_incident_action)
    return app


class Api:
    def __init__(self, client):
        self.client = client

    async def get(self, path):
        r = await self.client.get(path)
        return r.status, await r.json()

    async def post(self, path, **body):
        r = await self.client.post(path, json=body)
        return r.status, await r.json()


@pytest.fixture
async def api(brain):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(_app())) as client:
        yield Api(client)


async def _source(api, key):
    _, out = await api.get("/sources")
    return next(s for s in out["data"]["sources"] if s["type"] == key)


async def test_change_persists_reads_back_and_decides_delivery(api, brain, monkeypatch):
    from navig.notify import dispatch, store

    status, out = await api.post("/policy", type="sale", patch={"paused_until": -1})
    assert status == 200 and out["data"]["source"]["state"] == "paused"

    monkeypatch.setattr(store, "_initialised", False)  # a restarted Brain
    assert (await _source(api, "sale"))["policy"]["paused_until"] == -1
    _, prefs = await api.get("/prefs")
    assert prefs["data"]["policies"]["sale"]["paused_until"] == -1
    assert "policy" in prefs["data"]["capabilities"]

    held = await dispatch("sale", "one")
    assert brain == []
    _, why = await api.get(f"/explain/{held['feed_id']}")
    assert why["data"]["steps"][-1]["rule"] == "paused"

    # …and back again from the other app.
    status, out = await api.post("/policy", type="sale", reset=True)
    assert out["data"]["policy"]["is_default"] is True
    await dispatch("sale", "two")
    assert len(brain) == 1
    row = await _source(api, "sale")
    assert row["telegram_7d"]["accepted"] == 1 and row["telegram_7d"]["suppressed"] == 1
    assert row["last"]["outcome"] == "accepted"


async def test_turning_the_cell_off_and_on_again(api, brain):
    from navig.notify import dispatch

    await api.post("/prefs", type="sale", channel="telegram", enabled=False)
    assert (await _source(api, "sale"))["state"] in ("recorded_only", "telegram_off")
    await dispatch("sale", "one")
    assert brain == []
    await api.post("/prefs", type="sale", channel="telegram", enabled=True)
    assert (await _source(api, "sale"))["state"] == "on"
    await dispatch("sale", "two")
    assert len(brain) == 1


async def test_bad_edits_are_refused_and_change_nothing(api):
    for body in (
        {"type": "sale"}, {"type": "sale", "patch": None}, {"type": "sale", "patch": {"x": 1}},
        {"type": "nope", "patch": {"only_changes": True}}, {"type": "mail_otp", "patch": {"delivery": "digest"}},
    ):
        status, out = await api.post("/policy", **body)
        assert status == 400 and out["ok"] is False, body
    assert (await api.post("/prefs", key="timezone", value="Mars/Base"))[0] == 400
    assert (await _source(api, "sale"))["policy"]["is_default"]


async def test_preview_sends_nothing(api, brain):
    from navig.notify import feed

    status, out = await api.post("/preview", type="system_alert")
    assert status == 200 and "restarting" in out["data"]["text"]
    assert out["data"]["buttons"][0][0] == "View checks"
    assert (await api.post("/preview", type="nope"))[0] == 400
    assert brain == [] and feed.list_items() == []


async def test_incident_actions_and_errors(api, brain):
    from navig.notify import incidents

    inc = await incidents.observe(host="Box", checks=[incidents.Check("web", "restarting", "3")])
    _, out = await api.get("/incidents")
    assert out["data"]["incidents"][0]["headline"].startswith("Box")
    _, out = await api.post(f"/incidents/{inc['id']}", action="acknowledge")
    assert out["data"]["acknowledged_at"] and out["data"]["state"] == "firing"
    _, out = await api.post(f"/incidents/{inc['id']}", action="snooze", minutes=30)
    assert out["data"]["snoozed_until"]
    _, out = await api.post(f"/incidents/{inc['id']}", action="unsnooze")
    assert out["data"]["snoozed_until"] is None
    assert (await api.post(f"/incidents/{inc['id']}", action="resolve"))[0] == 400
    assert (await api.post("/incidents/nope", action="acknowledge"))[0] == 404


def test_the_routes_are_registered():
    from pathlib import Path

    import navig.gateway.deck as deck

    text = Path(deck.__file__).read_text(encoding="utf-8")
    for path in ("sources", "policy", "explain/{feed_id}", "preview", "incidents", "incidents/{id}"):
        assert f'"/api/deck/notify/{path}"' in text
