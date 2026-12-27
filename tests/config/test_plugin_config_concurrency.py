"""``set_plugin_config`` must not bring back a key another process just removed."""

from __future__ import annotations

from pathlib import Path

import pytest

from navig.config import ConfigManager


def test_a_stale_manager_does_not_resurrect_a_removed_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    gateway, cli = ConfigManager(), ConfigManager()
    gateway.set_plugin_config("voice", "devices", {"dev-a": {"room": "x"}, "dev-b": {"room": "y"}})
    assert set(gateway.get_plugin_config("voice", "devices")) == {"dev-a", "dev-b"}
    cli.set_plugin_config("voice", "devices", {"dev-b": {"room": "y"}})
    gateway.set_plugin_config("voice", "language", "ru")

    fresh = ConfigManager()
    assert set(fresh.get_plugin_config("voice", "devices")) == {"dev-b"}
    assert fresh.get_plugin_config("voice", "language") == "ru"
