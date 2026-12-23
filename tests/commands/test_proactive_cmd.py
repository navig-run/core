"""`navig proactive status` / `setup` against real-world shapes of the config file."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from navig.commands import proactive as proactive_cmd


def _cm(config: dict, config_dir: Path | None = None):
    return SimpleNamespace(
        get_global_config=lambda: config,
        global_config_path=(config_dir / "config.yaml") if config_dir else None,
    )


@pytest.mark.parametrize("config", [
    {"proactive": None},
    {"proactive": False},
    {"proactive": {"calendar": None, "email": False}},
])
def test_status_treats_a_placeholder_section_as_not_configured(
    monkeypatch: pytest.MonkeyPatch, capsys, config: dict,
) -> None:
    # `proactive:` (null) or `proactive: false` used to raise AttributeError on `.get`.
    monkeypatch.setattr("navig.config.get_config_manager", lambda: _cm(config))
    proactive_cmd.proactive_status()
    out = capsys.readouterr().out
    assert "Calendar: not configured" in out
    assert "Email: not configured" in out


@pytest.mark.parametrize("placeholder", ["proactive:\n", "proactive: false\n",
                                         "proactive:\n  calendar:\n"])
def test_setup_replaces_a_placeholder_section(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, placeholder: str,
) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("version: 1\n" + placeholder, encoding="utf-8")
    monkeypatch.setattr("navig.config.get_config_manager", lambda: _cm({}, tmp_path))

    proactive_cmd.proactive_setup(calendar_type="mock", email_type=None)

    saved = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert saved["version"] == 1
    assert saved["proactive"]["calendar"] == {"enabled": True, "provider": "mock"}


def test_setup_in_a_fresh_profile_keeps_the_base_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """With no config.yaml yet, setup used to create one holding ONLY `proactive`.

    Onboarding treats any existing config.yaml as done, so the base keys never came.
    """
    from navig.config import ConfigManager
    from navig.core.migrations import CURRENT_VERSION

    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "cfg"))
    cm = ConfigManager()
    assert not cm.global_config_path.exists()
    monkeypatch.setattr("navig.config.get_config_manager", lambda: cm)

    proactive_cmd.proactive_setup(calendar_type="mock", email_type=None)

    saved = yaml.safe_load(cm.global_config_path.read_text(encoding="utf-8"))
    assert saved["proactive"]["calendar"] == {"enabled": True, "provider": "mock"}
    assert saved["version"] == CURRENT_VERSION
    assert "execution" in saved
