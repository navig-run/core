"""MCP surface tests for the context-menu tools.

The invariants worth pinning: every tool is classified (no silent "safe" default),
the mutating ones refuse to run unconfirmed on *both* surfaces, and the read-only
ones are declared read-only so a client does not prompt for an audit.

The annotation layer (`navig.mcp.annotations`) is imported *inside* the one test that
needs it: it is a separate module that a checkout may not have yet, and a missing
optional layer must skip one assertion, not fail the whole bundle's tests.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from navig.mcp.tools import contextmenu as tools


class FakeServer:
    def __init__(self) -> None:
        self.tools: dict[str, dict] = {}
        self._tool_handlers: dict[str, object] = {}
        self._tool_safety: dict[str, str] = {}


@pytest.fixture
def server() -> FakeServer:
    fake = FakeServer()
    tools.register(fake)
    return fake


def test_register_publishes_schemas_handlers_and_safety(server):
    expected = {
        "desktop_context_menu_audit",
        "desktop_context_menu_plan",
        "desktop_context_menu_apply",
        "desktop_context_menu_verify",
        "desktop_context_menu_rollback",
        "desktop_context_menu_status",
    }
    assert set(server.tools) == expected
    assert set(server._tool_handlers) == expected
    assert set(server._tool_safety) == expected
    for name, schema in server.tools.items():
        assert schema["inputSchema"]["type"] == "object"
        assert schema["description"]
        assert name == schema["name"]


def test_mutating_tools_are_dangerous(server):
    assert server._tool_safety["desktop_context_menu_apply"] == "dangerous"
    assert server._tool_safety["desktop_context_menu_rollback"] == "dangerous"
    for name in (
        "desktop_context_menu_audit",
        "desktop_context_menu_plan",
        "desktop_context_menu_verify",
        "desktop_context_menu_status",
    ):
        assert server._tool_safety[name] == "safe"


def test_read_only_annotations_cover_the_readers(server):
    annotations = pytest.importorskip(
        "navig.mcp.annotations",
        reason="the MCP annotation layer is not present in this checkout",
    )
    for name in (
        "desktop_context_menu_audit",
        "desktop_context_menu_plan",
        "desktop_context_menu_status",
        "desktop_context_menu_verify",
    ):
        assert name in annotations.READ_ONLY_TOOLS
    assert "desktop_context_menu_apply" not in annotations.READ_ONLY_TOOLS
    assert "desktop_context_menu_rollback" not in annotations.READ_ONLY_TOOLS


def test_register_is_self_sufficient_without_safety_dict():
    class Bare:
        def __init__(self):
            self.tools = {}
            self._tool_handlers = {}

    bare = Bare()
    tools.register(bare)
    assert bare._tool_safety["desktop_context_menu_apply"] == "dangerous"


@pytest.mark.parametrize("value", [False, "false", 0, None, ""])
def test_apply_refuses_without_confirmation(value, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    result = tools._tool_apply({"profile": "developer-optimized", "confirm": value})
    assert result["error"] == "confirmation_required"
    assert "desktop_context_menu_plan" in result["detail"]


@pytest.mark.parametrize("value", [True, "true", "1", 1])
def test_confirmation_accepts_the_usual_truthy_spellings(value):
    assert tools._coerce_bool(value) is True


def test_rollback_refuses_without_confirmation(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    result = tools._tool_rollback({"confirm": False})
    assert result["error"] == "confirmation_required"


def test_audit_reports_windows_only_off_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert tools._tool_audit({})["error"] == "windows_only"
    assert tools._tool_plan({})["error"] == "windows_only"
    assert tools._tool_verify({})["error"] == "windows_only"
    assert tools._tool_apply({"confirm": True})["error"] == "windows_only"
    assert tools._tool_rollback({"confirm": True})["error"] == "windows_only"


def test_status_works_off_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    payload = tools._tool_status({})
    assert "manager" in payload
    assert payload["inventory"]["note"]


def test_unknown_profile_is_a_structured_error(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    result = tools._tool_plan({"profile": "not-a-profile"})
    assert result["error"] == "unknown_profile"


def test_verify_without_a_transaction_says_so(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    result = tools._tool_verify({})
    assert result["ok"] is False
    assert result["error"] == "no_transaction"


def test_audit_rejects_a_bad_context(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))
    result = tools._tool_audit({"context": "kitchen-sink"})
    assert result["error"] == "bad_context"
    assert "files" in result["valid"]


def test_apply_with_entry_and_action_uses_the_engine(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("NAVIG_CONTEXTMENU_DIR", str(tmp_path / "cm"))

    from navig.contextmenu.model import Context, Entry, RegistryRef

    entry = Entry(
        id="HKLM|Directory/shell/thing",
        label="Thing",
        context=Context.FOLDERS,
        ref=RegistryRef("HKLM", "Software\\Classes\\Directory\\shell\\thing"),
    )
    monkeypatch.setattr(
        "navig.contextmenu.audit", lambda backend=None: SimpleNamespace(entries=[entry])
    )

    seen: dict[str, object] = {}

    def fake_build_plan(profile, **kwargs):
        seen["profile_id"] = getattr(profile, "id", profile)
        seen["intents"] = getattr(profile, "intents", [])
        plan = SimpleNamespace(edits=[], to_dict=lambda include_before=True: {})
        return plan

    def fake_apply(plan, **kwargs):
        seen["confirm"] = kwargs.get("confirm")
        return SimpleNamespace(
            to_dict=lambda: {"status": "verified", "applied": 1, "failed": [], "verified": True}
        )

    monkeypatch.setattr("navig.contextmenu.build_plan", fake_build_plan)
    monkeypatch.setattr("navig.contextmenu.apply", fake_apply)

    result = tools._tool_apply(
        {"entry": "Thing", "action": "hide", "confirm": True}
    )
    assert result["status"] == "verified"
    assert seen["profile_id"] == "mcp-hide"
    assert seen["confirm"] is True
