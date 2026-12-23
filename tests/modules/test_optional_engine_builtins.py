"""A builtin whose engine is an optional extra is listed only when that engine is installed.

`navig-blackbox` became `pip install navig[blackbox]`, but the builtin `blackbox` ModuleDef
stayed registered and enabled, so a bare install's catalog advertised a capability whose
first use raises the install-required ImportError.
"""

from __future__ import annotations

import importlib.util

import pytest

import navig.modules.registry as reg


@pytest.fixture(autouse=True)
def _isolate_registry(monkeypatch):
    saved = list(reg._EXTERNAL_DEFS)
    saved_registry = reg._REGISTRY
    # The installed plugin registers its own `blackbox` def — keep only core's builtins.
    reg._EXTERNAL_DEFS[:] = [m for m in saved if m.id != "blackbox"]
    monkeypatch.setattr(reg, "_load_entry_point_plugins_once", lambda: None)
    monkeypatch.setattr(reg.ModuleRegistry, "_discover_plugins", lambda self: None)
    monkeypatch.setattr(reg.ModuleRegistry, "_discover_launchers", lambda self: None)
    yield
    reg._EXTERNAL_DEFS[:] = saved
    reg._REGISTRY = saved_registry


def _ids_with_spec(monkeypatch, present: bool) -> set[str]:
    real = importlib.util.find_spec

    def fake(name, *a, **kw):
        if name == "navig_blackbox":
            return real("navig") if present else None
        return real(name, *a, **kw)

    monkeypatch.setattr(importlib.util, "find_spec", fake)
    registry = reg.ModuleRegistry().discover()
    return set(registry._defs)


def test_bare_install_does_not_list_blackbox(monkeypatch):
    ids = _ids_with_spec(monkeypatch, present=False)
    assert "blackbox" not in ids
    assert "vault" in ids  # ordinary builtins are untouched


def test_installed_engine_lists_blackbox(monkeypatch):
    assert "blackbox" in _ids_with_spec(monkeypatch, present=True)
