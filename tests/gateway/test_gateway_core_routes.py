"""Integration tests for gateway core/deck route behavior."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.integration

# require_bearer_auth fails closed (503) when the gateway has no token, so the default
# gateway carries a test token and every guarded request (including the WS handshake)
# authenticates with it. Tests that pin the 401 path pass their own token explicitly.
_TEST_TOKEN = "top-secret"
_AUTH = {"Authorization": f"Bearer {_TEST_TOKEN}"}


def _build_gateway(*, auth_token: str | None = _TEST_TOKEN):
    now = datetime.now()
    session = SimpleNamespace(messages=["hi"], created_at=now, updated_at=now)

    gateway = MagicMock()
    gateway.start_time = now - timedelta(seconds=30)
    gateway.running = True
    gateway.config = SimpleNamespace(
        port=8789,
        host="127.0.0.1",
        heartbeat_enabled=True,
        heartbeat_interval="30m",
        auth_token=auth_token,
    )
    gateway.sessions = SimpleNamespace(sessions={"telegram:1": session})
    gateway.heartbeat_runner = None
    gateway.cron_service = None
    gateway.router = MagicMock()
    gateway.router.route_message = AsyncMock(return_value="ok")
    gateway.system_events = MagicMock()
    gateway.system_events.enqueue = AsyncMock()
    gateway.stop = AsyncMock()
    # The live route handlers gate on this before acting; the deleted _handle_* twins
    # did not, which is one more way they were the less safe copy. None == allowed.
    gateway.policy_check = AsyncMock(return_value=None)
    return gateway


def _build_core_app(gateway):
    pytest.importorskip("aiohttp")
    from aiohttp import web

    from navig.gateway.routes.core import register

    app = web.Application()
    register(app, gateway)
    return app


async def test_core_health_status_and_message():
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    gateway = _build_gateway()
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        health = await client.get("/health")
        assert health.status == 200
        health_body = await health.json()
        assert health_body["ok"] is True
        assert health_body["data"]["status"] == "ok"

        status = await client.get("/status", headers=_AUTH)
        assert status.status == 200
        status_body = await status.json()
        assert status_body["ok"] is True
        assert status_body["data"]["status"] == "running"
        assert status_body["data"]["config"]["port"] == 8789

        message = await client.post(
            "/message",
            json={"channel": "http", "user_id": "u1", "message": "hello"},
            headers=_AUTH,
        )
        assert message.status == 200
        message_body = await message.json()
        assert message_body["ok"] is True
        assert message_body["data"]["response"] == "ok"


async def test_core_websocket_flow():
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    gateway = _build_gateway()
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        ws = await client.ws_connect("/ws", headers=_AUTH)

        assert hasattr(gateway, "ws_connections")
        assert len(gateway.ws_connections) == 1

        await ws.send_json({"action": "ping"})
        msg = await ws.receive()
        pong = json.loads(msg.data)
        assert pong["action"] == "pong"

        await ws.send_json({"action": "subscribe", "topic": "events.system"})
        msg = await ws.receive()
        subscribed = json.loads(msg.data)
        assert subscribed["action"] == "subscribed"
        assert subscribed["topic"] == "events.system"
        assert "events.system" in subscribed["subscriptions"]

        await ws.send_json({"action": "message", "message": "status"})
        msg = await ws.receive()
        routed = json.loads(msg.data)
        assert routed["action"] == "response"
        assert routed["ok"] is True
        assert routed["data"]["response"] == "ok"

        await ws.send_json({"action": "unsupported"})
        msg = await ws.receive()
        unsupported = json.loads(msg.data)
        assert unsupported["error_code"] == "unsupported_action"

        await ws.close()


@pytest.mark.timeout(60)
async def test_ws_topic_filtering_end_to_end():
    """Subscriptions on /ws must be honored by the broadcast path.

    - subscribed to a matching topic (exact or glob) → receives the broadcast
    - subscribed to a non-matching topic → does NOT receive it
    - never subscribed → receives everything (backward compatible)

    Regression for the write-only `_ws_subscriptions` map (ws-smoke-report
    known issue 1): on the old code every client received every broadcast.
    """
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.channel_router import ChannelRouter

    gateway = _build_gateway()
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        ws_match = await client.ws_connect("/ws", headers=_AUTH)  # subscribes to "status"
        ws_glob = await client.ws_connect("/ws", headers=_AUTH)  # subscribes to "stat*"
        ws_other = await client.ws_connect("/ws", headers=_AUTH)  # subscribes to "other.topic"
        ws_legacy = await client.ws_connect("/ws", headers=_AUTH)  # never subscribes

        for sock, topic in ((ws_match, "status"), (ws_glob, "stat*"), (ws_other, "other.topic")):
            await sock.send_json({"action": "subscribe", "topic": topic})
            ack = json.loads((await sock.receive()).data)
            assert ack["action"] == "subscribed"

        # Drive the real broadcast site (channel_router._broadcast_status).
        router = ChannelRouter(gateway)
        await router._broadcast_status("telegram:1", "thinking…")

        for sock in (ws_match, ws_glob, ws_legacy):
            msg = await sock.receive(timeout=2)
            body = json.loads(msg.data)
            assert body["type"] == "status"
            assert body["session"] == "telegram:1"
            assert body["message"] == "thinking…"

        # The non-matching subscriber must NOT have received the status.
        # Marker trick: the next frame it sees after an app-level ping must be
        # the pong — if the status had been delivered it would arrive first.
        await ws_other.send_json({"action": "ping"})
        first = json.loads((await ws_other.receive(timeout=2)).data)
        assert first["action"] == "pong", f"filtered client received broadcast: {first}"

        for sock in (ws_match, ws_glob, ws_other, ws_legacy):
            await sock.close()


async def test_ws_broadcast_prunes_dead_connection():
    """broadcast_ws is best-effort: a failing socket never blocks the rest and
    is pruned (connection + subscription entry) so it stops consuming pushes."""

    from navig.gateway.ws_broadcast import broadcast_ws

    class _DeadWS:
        async def send_json(self, payload):
            raise ConnectionResetError("gone")

    class _LiveWS:
        def __init__(self):
            self.sent = []

        async def send_json(self, payload):
            self.sent.append(payload)

    gw = SimpleNamespace()
    dead, live = _DeadWS(), _LiveWS()
    gw.ws_connections = {dead, live}
    gw._ws_subscriptions = {id(dead): set(), id(live): set()}

    delivered = await broadcast_ws(gw, {"type": "status"}, topic="status")

    assert delivered == 1
    assert live.sent == [{"type": "status"}]
    assert dead not in gw.ws_connections
    assert id(dead) not in gw._ws_subscriptions
    assert id(live) in gw._ws_subscriptions


@pytest.mark.timeout(60)
async def test_ws_server_heartbeat_reaps_dead_client(monkeypatch):
    """The server must ping and close a client that never answers.

    Regression for the missing server-side heartbeat (ws-smoke-report known
    issue 3): on the old code the server never pinged, so this test's receive
    loop would see neither a PING nor a close and time out.
    """
    pytest.importorskip("aiohttp")
    import asyncio

    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setattr("navig.gateway.routes.core.WS_HEARTBEAT_SECONDS", 0.1)

    gateway = _build_gateway()
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        # autoping=False: this client never answers protocol PINGs — a zombie.
        ws = await client.ws_connect("/ws", headers=_AUTH, autoping=False)
        assert len(gateway.ws_connections) == 1

        saw_ping = False
        closed = False
        for _ in range(20):
            msg = await ws.receive(timeout=5)
            if msg.type == aiohttp.WSMsgType.PING:
                saw_ping = True
                continue
            if msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                closed = True
                break
        assert saw_ping, "server never sent a protocol PING"
        assert closed, "server never closed the unresponsive connection"

        # The handler's finally block must unregister the reaped connection.
        for _ in range(50):
            if len(gateway.ws_connections) == 0:
                break
            await asyncio.sleep(0.05)
        assert len(gateway.ws_connections) == 0


@pytest.mark.timeout(60)
async def test_ws_heartbeat_transparent_to_normal_clients(monkeypatch):
    """A listening client that answers protocol PINGs (every real WS stack
    does automatically while reading — browsers and Node `ws` even without
    reading) but never sends an app-level pong must survive multiple heartbeat
    intervals — the heartbeat must not break existing clients."""
    pytest.importorskip("aiohttp")
    import asyncio

    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setattr("navig.gateway.routes.core.WS_HEARTBEAT_SECONDS", 0.1)

    gateway = _build_gateway()
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        ws = await client.ws_connect("/ws", headers=_AUTH)  # autoping=True (default)

        # Sit in a receive loop for ~5 heartbeat intervals, like every real
        # consumer of /ws does (waiting for events). autoping answers the
        # server's protocol PINGs during the pending receive; nothing app-level
        # is ever sent. NB: bound the wait with an *external* wait_for —
        # `ws.receive(timeout=…)` re-arms its timer on every internal frame,
        # so heartbeat PINGs arriving faster than the timeout would make it
        # wait forever.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive(), timeout=0.5)

        await ws.send_json({"action": "ping"})
        pong = json.loads((await ws.receive(timeout=2)).data)
        assert pong["action"] == "pong"
        assert len(gateway.ws_connections) == 1

        await ws.close()


async def test_core_auth_enforced_when_token_is_set():
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    gateway = _build_gateway(auth_token="top-secret")
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        health = await client.get("/health")
        assert health.status == 200

        unauthorized = await client.get("/status")
        assert unauthorized.status == 401
        unauthorized_body = await unauthorized.json()
        assert unauthorized_body["error_code"] == "unauthorized"

        authorized = await client.get("/status", headers={"Authorization": "Bearer top-secret"})
        assert authorized.status == 200


async def test_deck_auth_middleware_allows_dev_header_user():
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck import register_deck_routes

    app = web.Application()
    register_deck_routes(
        app,
        bot_token="",
        allowed_users=[123],
        require_auth=True,
        deck_cfg={"dev_mode": True},
    )

    async with TestClient(TestServer(app)) as client:
        denied = await client.get("/api/deck/status")
        assert denied.status == 401

        allowed = await client.get("/api/deck/status", headers={"X-Telegram-User": "123"})
        assert allowed.status == 200
        allowed_body = await allowed.json()
        assert "avatar_state" in allowed_body


async def test_deck_status_reports_event_processor_health(tmp_path):
    """/api/deck/status carries the additive `events` block when the gateway
    exposes its SystemEventQueue — the surface `navig doctor` asserts on."""
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck import register_deck_routes
    from navig.gateway.system_events import SystemEventQueue

    queue = SystemEventQueue(storage_path=tmp_path)
    gateway = MagicMock()
    gateway.task_queue = None
    gateway.system_events = queue

    app = web.Application()
    app["gateway"] = gateway
    register_deck_routes(
        app,
        bot_token="",
        allowed_users=[123],
        require_auth=True,
        deck_cfg={"dev_mode": True},
    )

    async with TestClient(TestServer(app)) as client:
        headers = {"X-Telegram-User": "123"}

        # Processor not started: running=False must be visible (the failure class).
        await queue.emit("board_update", {"kind": "test"})
        resp = await client.get("/api/deck/status", headers=headers)
        assert resp.status == 200
        body = await resp.json()
        assert body["events"] == {"running": False, "pending": 1, "history": 0}
        assert "avatar_state" in body  # existing fields untouched — additive only

        try:
            await queue.start(replay_pending=False)
            resp = await client.get("/api/deck/status", headers=headers)
            body = await resp.json()
            assert body["events"]["running"] is True
            assert body["events"]["pending"] == 0
            assert body["events"]["history"] == 1  # stale backlog kept as discarded
        finally:
            await queue.stop()


async def test_deck_status_omits_events_without_gateway():
    """No gateway on the app (older mounts, isolated tests) → the field is
    absent, so consumers can tell 'not exposed' apart from 'not running'."""
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck import register_deck_routes

    app = web.Application()
    register_deck_routes(
        app,
        bot_token="",
        allowed_users=[123],
        require_auth=True,
        deck_cfg={"dev_mode": True},
    )

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/deck/status", headers={"X-Telegram-User": "123"})
        assert resp.status == 200
        body = await resp.json()
        assert "events" not in body


async def test_deck_auth_middleware_forbidden_user():
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck import register_deck_routes

    app = web.Application()
    register_deck_routes(
        app,
        bot_token="",
        allowed_users=[999],
        require_auth=True,
        deck_cfg={"dev_mode": True},
    )

    async with TestClient(TestServer(app)) as client:
        forbidden = await client.get("/api/deck/status", headers={"X-Telegram-User": "123"})
        assert forbidden.status == 403
        body = await forbidden.json()
        assert body["error"] == "forbidden"


# ---------------------------------------------------------------------------
# The routes that only had coverage through a DEAD twin
#
# `NavigGateway` carried `_handle_shutdown`, `_handle_heartbeat_trigger`,
# `_handle_proactive_*`, `_handle_engagement_*` and `_handle_approval_pending` — copies
# of these endpoints, registered nowhere, with **no auth check**. The only tests for
# these behaviours drove those copies, so the live authenticated handlers ran untested
# and the untested copies were one `add_get` away from being live.
#
# These exercise the registered routes over real HTTP, and assert the thing the dead
# twins could never have caught: that a configured token is actually required.
# ---------------------------------------------------------------------------

AUTHED_ENDPOINTS = [
    ("GET", "/proactive/status"),
    ("POST", "/proactive/start"),
    ("POST", "/proactive/stop"),
    ("POST", "/proactive/check"),
    ("GET", "/engagement/status"),
    ("POST", "/engagement/tick"),
    ("POST", "/heartbeat/trigger"),
    ("GET", "/approval/pending"),
    ("POST", "/shutdown"),
]


def _build_app_with(register_modules, gateway):
    pytest.importorskip("aiohttp")
    from aiohttp import web

    app = web.Application()
    for module in register_modules:
        module.register(app, gateway)
    return app


def _all_route_modules():
    from navig.gateway.routes import approval, core, heartbeat, proactive

    return [core, heartbeat, proactive, approval]


@pytest.mark.parametrize("method,path", AUTHED_ENDPOINTS)
async def test_endpoint_requires_the_configured_token(method, path):
    """With a token configured, an unauthenticated call must be refused.

    The deleted `_handle_*` twins answered these same paths with no auth check at all,
    so this is the assertion that never existed.
    """
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    gateway = _build_gateway(auth_token="s3cret")
    app = _build_app_with(_all_route_modules(), gateway)

    async with TestClient(TestServer(app)) as client:
        resp = await client.request(method, path)
        assert resp.status == 401, f"{method} {path} answered {resp.status} without a token"


async def test_shutdown_is_accepted_with_the_token():
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    gateway = _build_gateway(auth_token="s3cret")
    app = _build_app_with(_all_route_modules(), gateway)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/shutdown", headers={"Authorization": "Bearer s3cret"})
        assert resp.status == 200
        assert (await resp.json())["data"]["status"] == "shutting_down"


async def test_proactive_status_reports_the_engine_with_the_token(monkeypatch):
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.routes import proactive as proactive_routes

    engine = SimpleNamespace(
        running=True,
        last_check=None,
        last_check_status="ok",
        last_error=None,
        provider_status={"email": "ready"},
    )
    monkeypatch.setattr(proactive_routes, "get_proactive_engine", lambda: engine)

    gateway = _build_gateway(auth_token="s3cret")
    app = _build_app_with(_all_route_modules(), gateway)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/proactive/status", headers={"Authorization": "Bearer s3cret"})
        assert resp.status == 200
        payload = (await resp.json())["data"]
        assert payload["started"] is True
        assert payload["providers"] == {"email": "ready"}


# ── /health identity: telling two local gateways apart ──────────────────────────
#
# One config dir can run two processes that both answer /health: the dedicated
# gateway child (self-healing bind, records its live port to gateway.json) and the
# telegram worker's embedded copy (binds the CONFIGURED port and never records).
# Both serve /api/deck/*, but only one runs whatever build a surface fast-forwarded
# to — so a client taking the first 200 can land on the process that lacks a route
# it just added.


def _health_app(served_port: int):
    pytest.importorskip("aiohttp")
    from aiohttp import web

    from navig.gateway.routes.core import register

    gw = _build_gateway()
    gw.config.port = served_port
    app = web.Application()
    register(app, gw)
    return app


async def _health_data(monkeypatch, recorded_port: int | None, served_port: int) -> dict:
    from aiohttp.test_utils import TestClient, TestServer

    from navig import gateway_client

    monkeypatch.setattr(
        gateway_client,
        "read_gateway_discovery",
        lambda: None if recorded_port is None else (recorded_port, "127.0.0.1"),
    )
    async with TestClient(TestServer(_health_app(served_port))) as client:
        resp = await client.get("/health")
        assert resp.status == 200
        return (await resp.json())["data"]


async def test_health_names_the_recorded_gateway_canonical(monkeypatch):
    record = await _health_data(monkeypatch, recorded_port=8790, served_port=8790)
    assert record["canonical"] is True
    assert record["port"] == 8790

    other = await _health_data(monkeypatch, recorded_port=8790, served_port=8789)
    assert other["port"] == 8789
    assert other["canonical"] is False, "the telegram worker's copy must not claim canonical"


async def test_health_stays_unambiguous_when_nothing_is_recorded(monkeypatch):
    # No gateway.json (fresh install, or a single-server setup): nothing to
    # disqualify, so a lone server is still the canonical one.
    rec = await _health_data(monkeypatch, recorded_port=None, served_port=8789)
    assert rec["canonical"] is True
    assert rec["port"] == 8789


async def test_a_listed_session_can_be_shown_and_cleared(tmp_path):
    """`session list` reads gw.sessions; show/clear must act on that same store.

    They used the /memory/* routes (the unrelated ConversationStore), so a session
    returned by `list` showed no messages and `clear` answered 404 without touching it.
    """
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.session_manager import SessionManager

    gateway = _build_gateway()
    gateway.sessions = SessionManager(tmp_path)
    key = "agent:default:telegram:42"
    await gateway.sessions.add_message(key, "user", "hello there")
    app = _build_core_app(gateway)

    async with TestClient(TestServer(app)) as client:
        listed = await (await client.get("/sessions", headers=_AUTH)).json()
        assert key in [s["key"] for s in listed["data"]["sessions"]]

        shown = await client.get(f"/sessions/{key}", headers=_AUTH)
        assert shown.status == 200
        messages = (await shown.json())["data"]["messages"]
        assert [m["content"] for m in messages] == ["hello there"]

        cleared = await client.delete(f"/sessions/{key}", headers=_AUTH)
        assert cleared.status == 200
        assert key not in gateway.sessions.sessions

        assert (await client.get(f"/sessions/{key}", headers=_AUTH)).status == 404
        assert (await client.delete(f"/sessions/{key}", headers=_AUTH)).status == 404
        assert key not in gateway.sessions.sessions, "a 404 read must not create the session"


async def test_single_session_routes_require_the_token(tmp_path):
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    app = _build_core_app(_build_gateway(auth_token="s3cret"))
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/sessions/k")).status == 401
        assert (await client.delete("/sessions/k")).status == 401


async def test_gateway_status_carries_the_event_processor_block():
    """/status is always mounted, so it carries `events` for no-deck installs (F0166)."""
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    gateway = _build_gateway()
    gateway.system_events = SimpleNamespace(running=False, pending_count=7, history_count=2)
    app = _build_core_app(gateway)  # core routes only — no deck routes registered

    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/api/deck/status", headers=_AUTH)).status == 404
        resp = await client.get("/status", headers=_AUTH)
        assert resp.status == 200
        body = await resp.json()
        assert body["data"]["events"] == {"running": False, "pending": 7, "history": 2}
