"""The cached ConfigManager follows NAVIG_CONFIG_DIR for reads AND writes.

Review F0276: ``global_config_dir`` is live, but ``hosts_dir`` was frozen when
the singleton was built, so after ``NAVIG_CONFIG_DIR`` moved a host save wrote
to the old tree while listing read the new one.
"""

from __future__ import annotations

import pytest

from navig import config as config_mod
from navig.platform import paths


@pytest.fixture
def _no_app_root(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "find_app_root", lambda *a, **k: None)
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    config_mod.reset_config_manager()
    yield
    config_mod.reset_config_manager()


def test_host_save_after_config_dir_moves_lands_where_it_is_read(
    _no_app_root, monkeypatch, tmp_path
):
    old_dir = tmp_path / "old"
    new_dir = tmp_path / "new"
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(old_dir))
    first = config_mod.get_config_manager()
    assert first.hosts_dir == old_dir / "hosts"

    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(new_dir))
    cm = config_mod.get_config_manager()
    cm.save_host_config("box", {"host": "10.0.0.7", "user": "ops"})

    assert (new_dir / "hosts" / "box.yaml").is_file()
    assert not (old_dir / "hosts" / "box.yaml").exists()
    assert "box" in config_mod.get_config_manager().list_hosts()


def test_cached_instance_is_reused_while_the_dir_is_unchanged(
    _no_app_root, monkeypatch, tmp_path
):
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "cfg"))
    assert config_mod.get_config_manager() is config_mod.get_config_manager()


def test_explicit_config_dir_is_not_rebuilt_by_env_moves(_no_app_root, monkeypatch, tmp_path):
    explicit = tmp_path / "explicit"
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "a"))
    first = config_mod.get_config_manager(config_dir=explicit)
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "b"))
    assert config_mod.get_config_manager(config_dir=explicit) is first
