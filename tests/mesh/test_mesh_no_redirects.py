"""A LAN peer must not be able to bounce the daemon somewhere it never validated.

``is_lan_gateway_url`` vets a peer's ``gateway_url`` once, at registration. The probe
(``GET /health``) and the chat forwarder (``POST /llm/chat``, carrying the mesh bearer)
then used aiohttp's default ``allow_redirects=True``, so a peer answering 302 could send the
daemon to a public host or the cloud metadata endpoint with no check applied to that hop.
Both requests now refuse redirects; a 3xx is a failed hop.

The redirect target here is a second route on the same local server, so "was it followed"
is observed directly — no network leaves the machine.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

aiohttp = pytest.importorskip("aiohttp")
from aiohttp import web  # noqa: E402


async def _serve(handler_path: str, method: str):
    hits: list[str] = []

    async def _redirect(request):
        hits.append("origin")
        raise web.HTTPFound("/landing")

    async def _landing(request):
        hits.append("landing")
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_route(method, handler_path, _redirect)
    app.router.add_route("*", "/landing", _landing)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}", hits


def test_probe_does_not_follow_a_redirect():
    from navig.mesh.discovery import MeshDiscovery

    async def _run():
        runner, base, hits = await _serve("/health", "GET")
        try:
            registry = MagicMock()
            disc = MeshDiscovery(registry)
            await disc._probe_peer(SimpleNamespace(node_id="peer-x", gateway_url=base))
            return registry, hits
        finally:
            await runner.cleanup()

    registry, hits = asyncio.run(_run())
    assert hits == ["origin"], f"the redirect was followed: {hits}"
    registry.record_probe_failure.assert_called_once_with("peer-x")
    registry.record_probe_success.assert_not_called()


def test_forwarder_does_not_follow_a_redirect():
    from navig.mesh import router

    async def _run():
        runner, base, hits = await _serve("/llm/chat", "POST")
        try:
            registry = MagicMock()
            with (
                patch.object(router, "get_registry", return_value=registry),
                patch.object(router, "_get_mesh_token", return_value="mesh-secret"),
            ):
                result = await router._forward(
                    SimpleNamespace(node_id="peer-y", gateway_url=base), {"message": "hi"}
                )
            return result, registry, hits
        finally:
            await runner.cleanup()

    result, registry, hits = asyncio.run(_run())
    assert result is None
    assert hits == ["origin"], f"the redirect was followed: {hits}"
    registry.record_probe_failure.assert_called_once_with("peer-y")
