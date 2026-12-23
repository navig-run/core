"""Reconnecting a dropped MCP client must tear down the dead transport first.

When a transport's reader/listener dies, ``is_connected`` goes False while the
subprocess / HTTP session stays allocated. ``connect()`` used to build a new transport
and overwrite ``_transport`` without closing the old one (a leak per drop), and kept the
old discovery caches and ``_initialized`` flag — so removed tools stayed advertised and
the new transport read as connected before its handshake completed.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from navig.mcp.client import MCPClient, MCPClientConfig

pytestmark = pytest.mark.unit


def _transport(*, connected: bool) -> MagicMock:
    t = MagicMock()
    t.is_connected = MagicMock(return_value=connected)
    t.connect = AsyncMock()
    t.disconnect = AsyncMock()
    return t


async def test_reconnect_closes_the_dead_transport_and_clears_state(monkeypatch):
    client = MCPClient(MCPClientConfig(id="srv", command="dummy"))
    dead = _transport(connected=False)
    client._transport = dead
    client._initialized = True
    client._tools = {"removed_tool": MagicMock()}

    fresh = _transport(connected=True)
    monkeypatch.setattr(client, "_build_transport", lambda: fresh)

    seen_during_handshake: dict[str, object] = {}

    async def _initialize() -> None:
        seen_during_handshake["connected"] = client.is_connected
        seen_during_handshake["tools"] = list(client._tools)
        client._capabilities = None

    monkeypatch.setattr(client, "_initialize", _initialize)

    await client.connect()

    dead.disconnect.assert_awaited_once()
    assert seen_during_handshake == {"connected": False, "tools": []}
    assert client._transport is fresh
    assert client.is_connected is True
    assert client.tools == []


async def test_a_failing_teardown_still_resets_state(monkeypatch):
    client = MCPClient(MCPClientConfig(id="srv", command="dummy"))
    dead = _transport(connected=False)
    dead.disconnect = AsyncMock(side_effect=OSError("pipe already closed"))
    client._transport = dead
    client._initialized = True
    client._tools = {"removed_tool": MagicMock()}

    fresh = _transport(connected=True)
    monkeypatch.setattr(client, "_build_transport", lambda: fresh)
    monkeypatch.setattr(client, "_initialize", AsyncMock())

    await client.connect()

    assert client._transport is fresh
    assert client.tools == []
