"""The plugin list one navig cached is not handed to another copy on the same machine."""
from __future__ import annotations

import os

from navig.plugins import PluginManager


def test_two_copies_sharing_a_cache_see_their_own_plugins(tmp_path):
    managers = []
    for copy, plugin in (("installed", "one"), ("checkout", "two")):
        folder = tmp_path / copy / plugin
        folder.mkdir(parents=True)
        (folder / "plugin.py").write_text(f'name = "{plugin}"\n', encoding="utf-8")
        os.utime(folder.parent, (1_000, 1_000))
        manager = PluginManager()
        manager.config = type("Config", (), {"cache_dir": tmp_path, "is_plugin_disabled": lambda *_: False})()
        manager.plugin_dirs = [tmp_path / "none", folder.parent]
        managers.append(manager)
    first, second = managers
    assert set(first.discover_plugins()) == {"one"}
    assert set(second.discover_plugins()) == {"two"}
    assert set(second.discover_plugins()) == {"two"}  # from its own cache this time
