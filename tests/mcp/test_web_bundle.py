"""``--only web``: the narrow read-only bundle a client connects to read pages."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.mcp.tools import register_all_tools, system
from navig.tools import adaptive_read


def _serve(only=None):
    server = SimpleNamespace(tools={}, _config={})
    register_all_tools(server, only=only)
    return server


def test_web_serves_two_read_tools_and_never_a_command_runner():
    server = _serve(["web"])
    assert set(server.tools) == {"navig_web_fetch", "navig_web_search"}
    assert set(server._tool_handlers) == set(server.tools)
    assert all(t["annotations"]["readOnlyHint"] for t in server.tools.values())


def test_web_beside_system_keeps_every_system_tool():
    assert {"navig_run_command", "navig_web_fetch"} <= set(_serve(["system", "web"]).tools)


def test_an_unknown_bundle_still_fails_and_names_web():
    with pytest.raises(ValueError, match="web"):
        _serve(["wbe"])


@pytest.mark.parametrize(
    ("setting", "only", "evidence"),
    [
        ({}, "web", True),
        ({}, "system", False),
        ({"adaptive": "false"}, "web", False),  # the documented rollback wins
        ({"adaptive": True}, "system", True),
    ],
)
def test_the_web_bundle_returns_evidence_unless_it_is_switched_off(monkeypatch, setting, only, evidence):
    monkeypatch.setattr(adaptive_read, "_settings", lambda: setting)
    monkeypatch.setattr(system, "_adaptive_web_fetch", lambda *a: {"evidence": True})
    monkeypatch.setattr(
        "navig.tools.web.web_fetch",
        lambda **kw: SimpleNamespace(success=False, error="plain reader"),
    )
    out = _serve([only])._tool_handlers["navig_web_fetch"](SimpleNamespace(_config={}), {"url": "https://a.example"})
    assert out == ({"evidence": True} if evidence else {"error": "plain reader"})
