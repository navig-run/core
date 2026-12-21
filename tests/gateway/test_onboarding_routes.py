"""`/api/deck/onboarding` over aiohttp: operator-only, the full business vertical slice,
errors as envelopes (never a trace), and the AI path falling back to the form."""

from __future__ import annotations

import types

import pytest

pytest.importorskip("aiohttp")

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from navig.gateway.deck.routes import onboarding as routes  # noqa: E402
from tests.onboarding._setup_env import setup_env  # noqa: E402, F401 — fixture


def _app(*, operator: bool) -> web.Application:
    @web.middleware
    async def _auth(request, handler):  # noqa: ANN001, ANN202
        request["deck_auth_local"] = operator
        return await handler(request)

    app = web.Application(middlewares=[_auth])
    app["gateway"] = types.SimpleNamespace(channels={})
    routes.register(app)
    return app


async def test_non_operator_is_refused(setup_env):
    async with TestClient(TestServer(_app(operator=False))) as c:
        for method, path in (("GET", "/api/deck/onboarding"), ("POST", "/api/deck/onboarding/plan/apply")):
            res = await c.request(method, path, json={})
            assert res.status == 403


async def test_business_vertical_slice(setup_env):
    async with TestClient(TestServer(_app(operator=True))) as c:
        async def post(path, body):
            res = await c.post(path, json=body)
            return res.status, await res.json()

        s, b = await post("/api/deck/onboarding/answer", {"stage": "welcome"})
        assert s == 200
        await post("/api/deck/onboarding/answer", {"stage": "language", "value": "fr"})
        s, b = await post("/api/deck/onboarding/answer", {"stage": "purpose", "value": "business"})
        assert b["data"]["next"] == "business_profile"

        s, b = await post("/api/deck/onboarding/answer",
                          {"stage": "business_profile", "value": {"industry": "plumbing", "team_size": 5}})
        assert s == 200

        res = await c.get("/api/deck/onboarding/templates")
        data = (await res.json())["data"]
        assert data["suggested"] == "field-services" and data["errors"] == []

        res = await c.get("/api/deck/onboarding/plan?template=field-services")
        assert res.status == 200

        await post("/api/deck/onboarding/answer",
                   {"stage": "recommendations", "value": {"template": "field-services"}})
        s, b = await post("/api/deck/onboarding/plan/apply", {})
        assert s == 200 and b["data"]["failed"] == []

        s, b = await post("/api/deck/onboarding/complete", {})
        assert s == 409 and b["reason"] == "not_ready"   # no first success yet

        s, b = await post("/api/deck/onboarding/first-success", {})
        assert s == 200 and b["data"]["verified"] is True

        await post("/api/deck/onboarding/answer", {"stage": "ai_connection", "skip": True})
        s, b = await post("/api/deck/onboarding/complete", {})
        assert s == 200 and b["data"]["ready"] is True and b["data"]["completed_at"]
        assert "ai_connection" in b["data"]["limited"]


async def test_bad_input_is_an_envelope(setup_env):
    async with TestClient(TestServer(_app(operator=True))) as c:
        res = await c.post("/api/deck/onboarding/answer", json={"stage": "purpose", "value": "all"})
        body = await res.json()
        assert res.status == 400 and body["ok"] is False and "purpose" in body["error"]
        res = await c.post("/api/deck/onboarding/answer", data="not json")
        assert res.status == 400
        res = await c.post("/api/deck/onboarding/plan/apply", json={"items": "calendar"})
        assert res.status == 400


async def test_interpret_without_ai_offers_the_form(setup_env, monkeypatch):
    from navig.agent import business_profile

    def _down(text, **_k):
        raise business_profile.ProfileUnavailable("no AI connection answered")

    monkeypatch.setattr(business_profile, "interpret", _down)
    async with TestClient(TestServer(_app(operator=True))) as c:
        res = await c.post("/api/deck/onboarding/profile/interpret", json={"text": "plumbing in Lyon"})
        body = await res.json()
        assert res.status == 503 and body["fallback"] == "form"


async def test_an_internal_failure_never_leaks_a_trace(setup_env, monkeypatch):
    from navig.onboarding import journey

    def _boom():
        raise RuntimeError("C:\\Users\\secret\\path exploded")

    monkeypatch.setattr(journey, "snapshot", _boom)
    async with TestClient(TestServer(_app(operator=True))) as c:
        res = await c.get("/api/deck/onboarding")
        body = await res.json()
        assert res.status == 500 and "secret" not in body["error"] and body["reason"] == "internal"
