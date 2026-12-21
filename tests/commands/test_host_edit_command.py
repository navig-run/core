"""`navig host edit` — documented in two user guides, implemented, and reachable from nothing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import navig.commands.host as host_mod

runner = CliRunner()


@pytest.fixture
def edited(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(host_mod, "edit_host", lambda options: calls.append(options))
    monkeypatch.setattr(
        host_mod, "config_manager", SimpleNamespace(get_active_host=lambda: "active-box")
    )
    return calls


def test_a_named_host_is_opened(edited) -> None:
    result = runner.invoke(host_mod.host_app, ["edit", "production"], obj={})
    assert result.exit_code == 0, result.output
    assert edited[0]["host_name"] == "production"


def test_no_name_opens_the_active_host(edited) -> None:
    result = runner.invoke(host_mod.host_app, ["edit"], obj={})
    assert result.exit_code == 0, result.output
    assert edited[0]["host_name"] == "active-box"


def test_an_unknown_host_exits_2(monkeypatch) -> None:
    monkeypatch.setattr(
        host_mod,
        "config_manager",
        SimpleNamespace(get_active_host=lambda: None, host_exists=lambda _n: False),
    )
    monkeypatch.setattr(host_mod.ch, "error", lambda *_a, **_k: None)
    result = runner.invoke(host_mod.host_app, ["edit", "ghost"], obj={})
    assert result.exit_code == 2
