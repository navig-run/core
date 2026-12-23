"""The gateway-level memory routes answer this machine, or the gateway token — nobody else.

Measured 2026-12-20: `/memory/review` and `/api/memory/facts/*` are registered outside
`/api/deck`, so the deck auth middleware never sees them, and their handlers checked
nothing. The comment beside them said "so the page can call them on 127.0.0.1 without a
token", but nothing enforced the 127.0.0.1 part. With the listener on every interface,
any machine on the network could export every stored fact about the operator, import
facts of its own for the agent to believe, and approve or reject the pending ones.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from navig.gateway.deck import auth as deck_auth
from navig.gateway.deck.routes import memory as memory_routes
from navig.gateway.routes import core as core_routes

TOKEN = "gw_" + "t" * 40
LAN_PEER = "192.168.1.50"

MEMORY_ROUTES = [
    ("GET", "/memory/review"),
    ("GET", "/api/memory/facts/pending"),
    ("GET", "/api/memory/facts/export"),
    ("POST", "/api/memory/facts/import"),
    ("POST", "/api/memory/facts/all/approve"),
    ("POST", "/api/memory/facts/abc/reject"),
]


class _Store:
    """Stands in for the key-fact store; records what a caller managed to reach."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_pending(self, limit: int = 200) -> list:
        self.calls.append("pending")
        return []

    def export_json(self, approved_only: bool = True) -> str:
        self.calls.append("export")
        return "[]"

    def import_json(self, text: str) -> tuple[int, int]:
        self.calls.append("import")
        return (1, 0)

    def approve_all_pending(self) -> int:
        self.calls.append("approve_all")
        return 3

    def reject(self, fact_id: str, reason: str | None = None) -> bool:
        self.calls.append("reject")
        return True


@pytest.fixture
def store(monkeypatch) -> _Store:
    fake = _Store()
    monkeypatch.setattr(memory_routes, "_store", lambda: fake)
    return fake


@pytest.fixture
def app() -> web.Application:
    deck_auth.configure_deck_auth(
        bot_token="", allowed_users=[], require_auth=True, dev_mode=False,
        auth_max_age=3600, api_key="navig_" + "k" * 40, telegram_only=False,
    )
    application = web.Application()
    gateway = SimpleNamespace(config=SimpleNamespace(auth_token=TOKEN))
    core_routes.register(application, gateway)
    return application


async def _call(app: web.Application, method: str, path: str, *, peer: str, headers=None):
    transport = mock.Mock()
    transport.get_extra_info = lambda name, default=None: (
        (peer, 51000) if name == "peername" else default
    )
    request = make_mocked_request(
        method, path, headers=headers or {}, transport=transport, app=app, payload=mock.Mock()
    )
    request.read = mock.AsyncMock(return_value=b"[]")
    request.text = mock.AsyncMock(return_value="[]")
    request.json = mock.AsyncMock(return_value={})
    match = await app.router.resolve(request)
    assert match.http_exception is None, f"{method} {path} is not a registered route"
    request._match_info = match
    return await match.handler(request)


@pytest.mark.parametrize(("method", "path"), MEMORY_ROUTES)
async def test_a_network_peer_without_the_token_is_refused(app, store, method, path) -> None:
    response = await _call(app, method, path, peer=LAN_PEER)
    assert response.status == 401
    assert store.calls == [], "the handler ran for an unauthenticated network caller"


@pytest.mark.parametrize(("method", "path"), MEMORY_ROUTES)
async def test_a_forged_loopback_header_does_not_open_them(app, store, method, path) -> None:
    response = await _call(
        app, method, path, peer=LAN_PEER, headers={"X-Forwarded-For": "127.0.0.1"}
    )
    assert response.status == 401
    assert store.calls == []


@pytest.mark.parametrize(("method", "path"), MEMORY_ROUTES)
async def test_a_website_cannot_drive_them_through_the_operators_browser(
    app, store, method, path
) -> None:
    """A page open in the operator's browser reaches loopback, but carries its own Origin."""
    response = await _call(
        app, method, path, peer="127.0.0.1", headers={"Origin": "https://evil.example"}
    )
    assert response.status == 401
    assert store.calls == []


@pytest.mark.parametrize(
    ("method", "path", "reached"),
    [
        ("GET", "/api/memory/facts/pending", "pending"),
        ("GET", "/api/memory/facts/export", "export"),
        ("POST", "/api/memory/facts/import", "import"),
        ("POST", "/api/memory/facts/all/approve", "approve_all"),
        ("POST", "/api/memory/facts/abc/reject", "reject"),
    ],
)
async def test_the_review_page_on_this_machine_still_works(app, store, method, path, reached) -> None:
    """The page is served from this port, so its own requests are same-origin loopback."""
    for headers in ({}, {"Origin": "http://127.0.0.1:8789"}, {"Origin": "http://localhost:8789"}):
        store.calls.clear()
        response = await _call(app, method, path, peer="127.0.0.1", headers=headers)
        assert response.status == 200, headers
        assert store.calls == [reached]


async def test_the_review_page_itself_is_served_locally(app, store) -> None:
    response = await _call(app, "GET", "/memory/review", peer="127.0.0.1")
    assert response.status == 200
    assert "Memory Review" in response.text


async def test_the_gateway_token_opens_them_from_the_network(app, store) -> None:
    response = await _call(
        app, "GET", "/api/memory/facts/pending", peer=LAN_PEER,
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status == 200
    assert store.calls == ["pending"]


async def test_a_wrong_token_is_refused(app, store) -> None:
    response = await _call(
        app, "GET", "/api/memory/facts/export", peer=LAN_PEER,
        headers={"Authorization": "Bearer nope"},
    )
    assert response.status == 401
    assert store.calls == []
