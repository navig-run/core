"""The telegram worker binds the tool-approval gate before it serves tool routes.

The worker mounts the full gateway route set — `POST /mcp/tools/{name}/call` among it —
but never runs `NavigGateway._init_autonomous_modules`, the only place the gateway bound
`bind_approval_manager`. So the process-global ApprovalGate kept its single-operator
default, `_log_and_approve`: a dangerous MCP action called through the worker ran after
nothing but a warning. These tests pin that the gate has a real backend (or deny-all)
before the routes exist. aiohttp's network objects are stubbed; no socket is bound.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.daemon import telegram_worker as tw
from navig.tools import approval as appr


def _gateway(**extra) -> SimpleNamespace:
    base = dict(
        running=False,
        _runner=None,
        _app=None,
        _cors_middleware=lambda request, handler: handler(request),
        config=SimpleNamespace(host="127.0.0.1", port=0),
        approval_manager=None,
        audit_log=None,
        channels={},
    )
    base.update(extra)
    return SimpleNamespace(**base)


def test_the_gate_gets_a_real_approval_manager() -> None:
    from navig.approval import ApprovalManager

    gw = _gateway(config_manager=SimpleNamespace(global_config={}))
    tw._bind_tool_approvals(gw, {"allowed_users": []})

    assert isinstance(gw.approval_manager, ApprovalManager)
    assert appr.get_approval_gate().backend is not appr._log_and_approve


async def test_a_failed_bind_installs_deny_all_not_the_default() -> None:
    gw = _gateway()  # no config_manager: building the manager raises
    tw._bind_tool_approvals(gw, {})

    decision = await appr.get_approval_gate().check("bash_exec", "dangerous")
    assert decision == appr.ApprovalDecision.DENIED


async def test_routes_are_registered_only_after_the_gate_is_bound(monkeypatch) -> None:
    from aiohttp import web as aiohttp_web

    class _Runner:
        async def setup(self) -> None:
            pass

        async def cleanup(self) -> None:
            pass

    class _Site:
        async def start(self) -> None:
            pass

    monkeypatch.setattr(aiohttp_web, "AppRunner", lambda app, **kw: _Runner())
    monkeypatch.setattr(aiohttp_web, "TCPSite", lambda runner, host, port, **kw: _Site())
    import navig.core.plugins
    import navig.gateway.routes as routes

    monkeypatch.setattr(navig.core.plugins, "load_entry_point_plugins", lambda: [])
    seen: list[object] = []
    monkeypatch.setattr(
        routes, "register_all_routes", lambda app, gw: seen.append(appr.get_approval_gate().backend)
    )

    gw = _gateway(config_manager=SimpleNamespace(global_config={}))
    await tw._start_gateway_http(gw, {"allowed_users": []}, {"enabled": False})

    assert seen, "register_all_routes was never called"
    assert seen[0] is not appr._log_and_approve, (
        "the tool routes went live while the gate still approved dangerous calls"
    )


@pytest.fixture(autouse=True)
def _no_accept_guard(monkeypatch):
    import navig.platform.accept_guard

    monkeypatch.setattr(navig.platform.accept_guard, "install", lambda: None)
