"""The hub's MCP toggle hint must name a key the gateway boot path reads.

Gateway boot connects only ``mcp.servers``; ``mcp.clients`` is read solely by
``MCPClientManager.start()``, which no production path calls. The hint used to tell the
operator to toggle ``mcp.clients.<name>.enabled`` — a change the running gateway ignores.
"""

from __future__ import annotations

import pytest

from navig.hub.aggregator import apply_action

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("action", ["enable", "disable"])
def test_mcp_toggle_hint_names_mcp_servers(action):
    result = apply_action("mcp:fs", action)
    assert result["ok"] is False
    assert "mcp.servers" in result["message"]
    assert "mcp.clients" not in result["message"]
