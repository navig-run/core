"""The LAN join flow: serves bootstrap content (and only to the LAN), and pings back.

Regression targets, all verified broken before the fix:
  * every /install route 500'd — `GatewayConfig` has no `.get()`, and the handlers
    called `gw.config.get("gateway", ...)` (`install.py:131/132/152`);
  * the joiner's `/mesh/ping` carried no Authorization and was 401'd by
    bearer auth, while the one-liner echoed "joined the mesh!" anyway;
  * the token-bearing routes answered ANY requester, including a public IP.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration


def _gw():
    from navig.gateway.server import GatewayConfig

    config = GatewayConfig({"gateway": {"host": "127.0.0.1", "port": 8789}})
    config.auth_token = "admin-tok"
    return SimpleNamespace(
        config=config,
        config_manager=SimpleNamespace(
            global_config={
                "gateway": {"auth_token": "admin-tok", "mesh_token": "fleet-tok"}
            }
        ),
    )


@pytest.fixture(autouse=True)
def _fixed_lan_ip(request):
    """Pin `_lan_ip` so URL assertions are machine-independent.

    `_gw()` binds to `127.0.0.1`, and a loopback bind now advertises the LAN IP
    (the join page must hand other machines a URL they can open) — the real
    `_lan_ip()` would make every assertion depend on this machine's network.
    """
    from unittest.mock import patch

    if request.node.name.startswith("test_lan_ip_"):
        yield  # these tests exercise the real _lan_ip
        return
    with patch("navig.gateway.routes.install._lan_ip", return_value="192.0.2.77"):
        yield


@pytest.fixture()
def app():
    pytest.importorskip("aiohttp")
    from aiohttp import web

    from navig.gateway.routes import install as install_routes

    application = web.Application()
    install_routes.register(application, _gw())
    return application


async def _get(app, path: str):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        r = await client.get(path)
        return r.status, await r.text()


async def test_every_install_route_answers_200(app):
    """The old code 500'd on all of them (GatewayConfig.get AttributeError)."""
    for path in (
        "/install",
        "/install/windows.ps1",
        "/install/unix.sh",
        # aliases — every command ever printed for this flow keeps working
        "/install/windows",
        "/install/linux",
        "/install/mac",
    ):
        status, body = await _get(app, path)
        assert status == 200, f"{path} → {status}"
        assert body


async def test_the_script_the_old_one_liner_fetched_now_exists(app):
    """`/install/windows.ps1` 404'd, so every Windows join fell back to pip."""
    status, win = await _get(app, "/install/windows.ps1")
    assert status == 200
    assert "navig.run/install.ps1" in win


async def test_config_returns_url_token_and_hint(app):
    status, body = await _get(app, "/install/config")
    assert status == 200
    data = json.loads(body)
    assert data["gateway_url"].startswith("http://192.0.2.77:")
    assert data["mesh_token"] == "fleet-tok"
    assert data["install_hint"].endswith("/install/unix.sh | bash")
    assert data["install_hint_windows"].endswith("/install/windows.ps1 | iex")


async def test_scripts_ping_back_with_the_fleet_token(app):
    """The joiner authenticates /mesh/ping with the token its script carries."""
    status, win = await _get(app, "/install/windows.ps1")
    assert status == 200
    assert 'Authorization = "Bearer $Token"' in win
    assert "$Token   = 'fleet-tok'" in win

    status, nix = await _get(app, "/install/unix.sh")
    assert status == 200
    assert '"Authorization: Bearer $TOKEN"' in nix
    assert "TOKEN='fleet-tok'" in nix


async def test_page_shows_short_commands_and_never_the_token(app):
    """The old page printed the mesh token in the visible one-liner — screenshots, chat logs."""
    status, body = await _get(app, "/install")
    assert status == 200
    assert "fleet-tok" not in body
    assert "irm http://192.0.2.77:8789/install/windows.ps1 | iex" in body
    assert "curl -fsSL http://192.0.2.77:8789/install/unix.sh | bash" in body


async def test_page_makes_no_external_requests(app):
    """The QR came from api.qrserver.com — the LAN URL went to the internet, offline it broke."""
    _, body = await _get(app, "/install")
    assert "qrserver" not in body
    assert "<svg" in body and 'aria-label="Scan to open the NAVIG join page"' in body
    for marker in ('src="http', "src='http", "url(http", "@import", 'href="http'):
        assert marker not in body, f"external resource: {marker}"


async def test_page_copy_works_without_a_secure_context(app):
    """navigator.clipboard is undefined on plain-http LAN pages — Copy did nothing."""
    _, body = await _get(app, "/install")
    assert "isSecureContext" in body
    assert 'execCommand("copy")' in body
    assert "alert(" not in body  # no blocking dialogs


async def test_page_points_at_the_command_that_shows_peers(app):
    """`navig host list` never shows mesh peers; the old page told users to run it."""
    _, body = await _get(app, "/install")
    assert "navig mesh peers" in body
    assert "navig host list" not in body


async def test_page_and_scripts_declare_utf8():
    """PowerShell 5.1 decodes `irm` bodies by charset — without it, non-ASCII is mojibake."""
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.routes import install as install_routes

    application = web.Application()
    install_routes.register(application, _gw())
    async with TestClient(TestServer(application)) as client:
        for path in ("/install", "/install/windows.ps1", "/install/unix.sh"):
            r = await client.get(path)
            assert r.charset == "utf-8", path
            assert r.headers.get("Cache-Control") == "no-store", path


async def test_non_lan_requester_gets_403_not_a_secret():
    """A gateway reachable from the internet must hand nothing out."""
    from navig.gateway.routes import install as install_routes

    handler = install_routes._config(_gw())
    resp = await handler(SimpleNamespace(remote="8.8.8.8"))
    assert resp.status == 403
    body = json.loads(resp.body)
    assert body["error_code"] == "not_lan"
    assert "fleet-tok" not in resp.body.decode()


async def test_loopback_requester_is_lan():
    from navig.gateway.routes import install as install_routes

    handler = install_routes._config(_gw())
    resp = await handler(SimpleNamespace(remote="127.0.0.1"))
    assert resp.status == 200
    assert b"fleet-tok" in resp.body


@pytest.mark.parametrize(
    "marker",
    ["CF-Ray", "X-Navig-Via"],
    ids=["cloudflare-tunnel", "lighthouse-replay"],
)
async def test_tunneled_request_from_loopback_gets_no_bootstrap(marker):
    """A tunnel terminates on this machine, so `remote` is 127.0.0.1 — and the
    LAN check alone would hand it the mesh_token.

    Cloudflare stamps CF-Ray on everything it proxies and the lighthouse
    replay stamps X-Navig-Via; neither can be stripped by the caller, so either
    one means "not a LAN peer" no matter what the socket address says.
    """
    from navig.gateway.routes import install as install_routes

    handler = install_routes._config(_gw())
    req = SimpleNamespace(remote="127.0.0.1", headers={marker: "present"})
    resp = await handler(req)
    assert resp.status == 403
    body = json.loads(resp.body)
    assert body["error_code"] == "not_lan"
    assert "fleet-tok" not in resp.body.decode()


async def test_plain_loopback_with_headers_is_still_lan():
    """The marker is what refuses — not having headers at all (native, curl)."""
    from navig.gateway.routes import install as install_routes

    handler = install_routes._config(_gw())
    req = SimpleNamespace(remote="127.0.0.1", headers={})
    resp = await handler(req)
    assert resp.status == 200


# ── /mesh/ping: the joiner's credential ──────────────────────────────────────


def _ping_handler(gw=None):
    from navig.gateway.routes.mesh import _ping

    return _ping(gw or _gw())


def _req(headers: dict | None = None, payload: dict | None = None):
    async def json_body():
        return payload if payload is not None else {}

    return SimpleNamespace(
        headers=headers or {},
        remote="10.0.0.5",
        json=json_body,
    )


async def test_ping_accepts_the_fleet_mesh_token():
    """The one-liner's ping-back uses the token that flow distributed."""
    handler = _ping_handler()
    resp = await handler(
        _req(
            headers={"Authorization": "Bearer fleet-tok"},
            payload={"gateway_url": ""},
        )
    )
    # Auth PASSED — it got past the guard and failed on the empty URL (400),
    # not on credentials (401). No peer bootstrap is attempted.
    assert resp.status == 400


async def test_ping_still_accepts_the_admin_token():
    handler = _ping_handler()
    resp = await handler(
        _req(
            headers={"Authorization": "Bearer admin-tok"},
            payload={"gateway_url": ""},
        )
    )
    assert resp.status == 400


async def test_ping_without_credentials_is_401():
    handler = _ping_handler()
    resp = await handler(_req(headers={}, payload={"gateway_url": ""}))
    assert resp.status == 401


async def test_ping_with_a_foreign_token_is_401():
    handler = _ping_handler()
    resp = await handler(
        _req(headers={"Authorization": "Bearer wrong"}, payload={"gateway_url": ""})
    )
    assert resp.status == 401


async def test_ping_fails_closed_when_no_credential_is_configured():
    """Gate 0 behavior must survive the extra_tokens addition."""
    gw = _gw()
    gw.config.auth_token = None
    gw.config_manager.global_config = {"gateway": {}}
    handler = _ping_handler(gw)
    resp = await handler(_req(headers={"Authorization": "Bearer x"}))
    assert resp.status == 503


# ── /mesh/ping: a joiner that names itself "localhost" ───────────────────────


def test_loopback_gateway_url_is_rewritten_to_the_requester() -> None:
    """The join one-liner sent http://localhost:8789 — the hub then bootstrapped from ITSELF."""
    from navig.gateway.routes.mesh import _resolve_peer_url

    assert _resolve_peer_url("http://localhost:8789", "192.0.2.13") == "http://192.0.2.13:8789"
    assert _resolve_peer_url("http://127.0.0.1:8790", "10.0.0.5") == "http://10.0.0.5:8790"
    assert _resolve_peer_url("http://0.0.0.0:8789", "fd00::5") == "http://[fd00::5]:8789"


def test_a_real_peer_address_is_left_alone() -> None:
    from navig.gateway.routes.mesh import _resolve_peer_url

    assert _resolve_peer_url("http://192.0.2.13:8789", "192.0.2.99") == "http://192.0.2.13:8789"


def test_a_local_ping_keeps_its_loopback_url() -> None:
    """A ping from this same machine has no better address to offer."""
    from navig.gateway.routes.mesh import _resolve_peer_url

    assert _resolve_peer_url("http://localhost:8789", "127.0.0.1") == "http://localhost:8789"
    assert _resolve_peer_url("http://localhost:8789", "") == "http://localhost:8789"


def test_registry_never_files_its_own_record_as_a_peer(tmp_path, monkeypatch) -> None:
    """The self-bootstrap upserted this node's OWN record with is_self=False — it then
    listed itself in `navig mesh peers` and persisted that to mesh_peers.json."""
    from dataclasses import replace

    from navig.mesh.registry import NodeRegistry

    reg = NodeRegistry(tmp_path)
    own_id = reg._self.node_id
    reg.upsert_peer(replace(reg._self))  # what a self-bootstrap hands back
    assert reg.get_peers() == []
    assert reg._peers[own_id].is_self is True  # our own record is untouched

    other = replace(reg._self, node_id="navig-windows-laptop-0001")
    reg.upsert_peer(other)  # a real peer still registers
    assert [p.node_id for p in reg.get_peers()] == ["navig-windows-laptop-0001"]


# ---------------------------------------------------------------------------
# The URL the join page hands other machines. _gw() binds 127.0.0.1 — measured
# on the brain (2026-10-27): the page advertised http://127.0.0.1:8789, i.e. a
# joining laptop was told to fetch its command from ITSELF. The autouse
# _fixed_lan_ip pins _lan_ip at 192.0.2.77 (RFC 5737 documentation address).
# ---------------------------------------------------------------------------


def test_loopback_bound_gateway_advertises_a_reachable_url():
    from navig.gateway.routes import install as install_routes

    assert install_routes._get_my_url(_gw()) == "http://192.0.2.77:8789"


def test_a_routable_gateway_host_is_advertised_unchanged():
    from navig.gateway.routes import install as install_routes
    from navig.gateway.server import GatewayConfig

    gw = _gw()
    gw.config = GatewayConfig({"gateway": {"host": "192.0.2.10", "port": 8790}})
    assert install_routes._get_my_url(gw) == "http://192.0.2.10:8790"


def test_localhost_string_is_advertised_as_the_lan_ip():
    from navig.gateway.routes import install as install_routes
    from navig.gateway.server import GatewayConfig

    gw = _gw()
    gw.config = GatewayConfig({"gateway": {"host": "localhost", "port": 8789}})
    assert install_routes._get_my_url(gw) == "http://192.0.2.77:8789"


# ---------------------------------------------------------------------------
# The advertised URL follows the address the requester actually used. Before,
# it always came from `_lan_ip()` — the default-route interface — which on an
# offline LAN fell back to 127.0.0.1 and on a multi-homed brain named an
# interface the joiner might not share.
# ---------------------------------------------------------------------------


def _host_req(host: str):
    from aiohttp.test_utils import make_mocked_request

    return make_mocked_request("GET", "/install", headers={"Host": host})


@pytest.mark.parametrize(
    "host",
    ["192.0.2.10:8789", "outpost.local:8789", "[2001:db8::5]:8789", "brain"],
)
def test_the_host_the_requester_used_is_advertised(host: str) -> None:
    pytest.importorskip("aiohttp")
    from navig.gateway.routes import install as install_routes

    assert install_routes._advertised_url(_host_req(host), _gw()) == f"http://{host}"


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1:8789", "localhost:8789", "[::1]:8789", "0.0.0.0:8789", "app.localhost"],
)
def test_a_loopback_host_falls_back_to_the_lan_ip(host: str) -> None:
    pytest.importorskip("aiohttp")
    from navig.gateway.routes import install as install_routes

    assert install_routes._advertised_url(_host_req(host), _gw()) == "http://192.0.2.77:8789"


@pytest.mark.parametrize(
    "host",
    [
        "evil.example';iex(irm x)#",
        'a"b:8789',
        "user@192.0.2.10:8789",
        "192.0.2.10:8789/path",
        "192.0.2.10:99999",
        "",
    ],
)
def test_a_malformed_host_is_never_echoed(host: str) -> None:
    pytest.importorskip("aiohttp")
    from navig.gateway.routes import install as install_routes

    assert install_routes._advertised_url(_host_req(host), _gw()) == "http://192.0.2.77:8789"


async def test_the_scripts_carry_the_address_the_joiner_reached(app):
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        r = await client.get("/install/unix.sh", headers={"Host": "192.0.2.10:8789"})
        body = await r.text()
        cfg = await (await client.get("/install/config", headers={"Host": "192.0.2.10:8789"})).json()
    assert r.status == 200
    assert "GATEWAY='http://192.0.2.10:8789'" in body
    assert cfg["gateway_url"] == "http://192.0.2.10:8789"


def test_lan_ip_survives_a_lan_with_no_default_route(monkeypatch) -> None:
    """An offline LAN: the UDP 'connect' raises, so the resolver's address is used."""
    import socket as _socket

    from navig.gateway.routes import install as install_routes

    class _NoRoute:
        def __init__(self, *_a, **_k) -> None: ...

        def connect(self, _addr) -> None:
            raise OSError(101, "Network is unreachable")

        def close(self) -> None: ...

    monkeypatch.setattr(_socket, "socket", _NoRoute)
    monkeypatch.setattr(
        _socket, "gethostbyname_ex", lambda _n: ("h", [], ["127.0.1.1", "192.0.2.33"])
    )
    assert install_routes._lan_ip() == "192.0.2.33"
