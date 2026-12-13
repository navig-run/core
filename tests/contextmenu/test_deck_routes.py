"""Deck (NAVIG OS) route tests for the context-menu endpoints.

The handlers are called directly with a minimal fake request: what matters here is
the *admission policy* (local-only mutations, explicit confirmation, structured
errors), not aiohttp's routing, which the gateway already exercises.
"""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

# Importing the deck package pulls in the vault engine. A checkout whose dev venv
# lacks it cannot import these routes at all, so skip the module rather than fail for
# an environment gap that has nothing to do with the manager.
try:
    from navig.gateway.deck.routes import contextmenu as routes
except ImportError as _exc:  # pragma: no cover — environment dependent
    pytest.skip(f"deck routes unavailable: {_exc}", allow_module_level=True)


class FakeRequest:
    def __init__(self, body=None, query=None, remote="127.0.0.1", raw=None):
        self._body = body
        self._raw = raw
        self.query = query or {}
        self.remote = remote

    async def json(self):
        if self._raw is not None:
            raise ValueError("not json")
        return self._body


def payload(response) -> dict:
    return json.loads(response.text)


async def test_inventory_is_windows_only_off_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    response = await routes.handle_contextmenu_inventory(FakeRequest())
    assert response.status == 400
    assert payload(response)["code"] == "windows_only"


async def test_inventory_rejects_an_unknown_context(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "navig.contextmenu.audit",
        lambda backend=None: SimpleNamespace(to_dict=lambda: {"entries": []}),
    )
    response = await routes.handle_contextmenu_inventory(
        FakeRequest(query={"context": "kitchen-sink"})
    )
    assert response.status == 400
    assert payload(response)["code"] == "bad_context"


async def test_inventory_returns_entries(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "navig.contextmenu.audit",
        lambda backend=None: SimpleNamespace(
            to_dict=lambda: {
                "entries": [
                    {"context": "files", "extra": {}},
                    {"context": "folders", "extra": {"contexts": ["folders", "drives"]}},
                ]
            }
        ),
    )
    response = await routes.handle_contextmenu_inventory(FakeRequest())
    body = payload(response)
    assert body["ok"] is True
    assert body["count"] == 2
    filtered = await routes.handle_contextmenu_inventory(FakeRequest(query={"context": "drives"}))
    assert payload(filtered)["count"] == 1


async def test_apply_refuses_without_confirm(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    response = await routes.handle_contextmenu_apply(FakeRequest(body={"profile": "developer-optimized"}))
    assert response.status == 400
    assert payload(response)["code"] == "confirmation_required"


async def test_apply_refuses_a_remote_caller(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    response = await routes.handle_contextmenu_apply(
        FakeRequest(body={"confirm": True}, remote="203.0.113.7")
    )
    assert response.status == 403
    assert payload(response)["code"] == "local_only"


async def test_rollback_refuses_without_confirm(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    response = await routes.handle_contextmenu_rollback(FakeRequest(body={}))
    assert response.status == 400
    assert payload(response)["code"] == "confirmation_required"


async def test_plan_reports_an_unknown_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    response = await routes.handle_contextmenu_plan(FakeRequest(body={"profile": "nope"}))
    assert response.status == 404
    assert payload(response)["code"] == "unknown_profile"


async def test_plan_reports_an_unknown_entry(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    monkeypatch.setattr(
        "navig.contextmenu.audit", lambda backend=None: SimpleNamespace(entries=[])
    )
    response = await routes.handle_contextmenu_plan(
        FakeRequest(body={"entry": "nothing here", "action": "hide"})
    )
    assert response.status == 404
    assert payload(response)["code"] == "unknown_entry"


async def test_bad_json_body_is_a_structured_error(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    response = await routes.handle_contextmenu_plan(FakeRequest(raw="x"))
    assert response.status == 400
    assert payload(response)["code"] == "bad_request"


async def test_verify_without_history_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    response = await routes.handle_contextmenu_verify(FakeRequest(body={}))
    assert response.status == 404
    assert payload(response)["code"] == "no_transaction"


async def test_profiles_and_status_are_readable(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    profiles = payload(await routes.handle_contextmenu_profiles(FakeRequest()))
    assert {"windows-default", "developer-optimized", "minimal"} <= {
        p["id"] for p in profiles["profiles"]
    }
    status = payload(await routes.handle_contextmenu_status(FakeRequest()))
    assert status["transactions"] == 0


async def test_history_limit_is_clamped(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    body = payload(
        await routes.handle_contextmenu_history(FakeRequest(query={"limit": "abc"}))
    )
    assert body["transactions"] == []


def test_routes_are_registered_on_an_app():
    aiohttp = pytest.importorskip("aiohttp")
    app = aiohttp.web.Application()
    routes.register_contextmenu_routes(app)
    paths = {
        resource.canonical
        for resource in app.router.resources()
        if getattr(resource, "canonical", "")
    }
    assert "/api/deck/contextmenu/inventory" in paths
    assert "/api/deck/contextmenu/apply" in paths
    assert "/api/deck/contextmenu/rollback" in paths


async def test_switch_requires_confirmation_and_a_boolean(monkeypatch, backend):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("navig.contextmenu.registry.default_backend", lambda: backend)

    response = await routes.handle_contextmenu_switch(
        FakeRequest({"enabled": False})
    )
    assert response.status == 400
    assert payload(response)["code"] == "confirmation_required"

    response = await routes.handle_contextmenu_switch(
        FakeRequest({"enabled": "no", "confirm": True})
    )
    assert response.status == 400
    assert payload(response)["code"] == "bad_request"

    # a backend with no NAVIG Tools root has nothing to switch, and says so honestly
    response = await routes.handle_contextmenu_switch(
        FakeRequest({"enabled": False, "confirm": True})
    )
    assert response.status == 200
    assert payload(response)["changed"] == 0