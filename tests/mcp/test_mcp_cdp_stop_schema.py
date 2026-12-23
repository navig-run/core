"""cdp_stop / cdp_detach must not advertise a 9222 port default.

Their handlers resolve an omitted port from the launched-browser registry. A client
that materialises a schema ``default`` sends ``port=9222``, which ``_requested_port``
treats as explicit, so the advertised default silently bypassed that resolution.
"""

from __future__ import annotations

import pytest

from navig.mcp.tools.cdp import register


class _Server:
    def __init__(self) -> None:
        self.tools: dict = {}
        self._tool_handlers: dict = {}
        self._tool_safety: dict = {}


@pytest.mark.parametrize("name", ["cdp_stop", "cdp_detach"])
def test_stop_and_detach_port_has_no_default(name: str) -> None:
    server = _Server()
    register(server)

    prop = server.tools[name]["inputSchema"]["properties"]["port"]
    assert prop["type"] == "integer"
    assert "default" not in prop, f"{name} still advertises a port default"
    assert "9222" not in prop["description"]


def test_other_tools_keep_the_9222_default() -> None:
    server = _Server()
    register(server)

    assert server.tools["cdp_launch"]["inputSchema"]["properties"]["port"]["default"] == 9222
