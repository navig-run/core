"""Typing a command whose optional plugin is missing says how to install it.

It used to print "No such command 'matrix'. Did you mean? navig matrix", and a service
that registers the whole surface logged a warning per absent plugin at every start.
"""

from __future__ import annotations

import sys
import types

import pytest
import typer

from navig.cli import registration
from navig.plugins.require import PluginRequired, command_import_error

pytestmark = pytest.mark.unit

SHIM = '''
try:
    import navig_nope.commands.thing as _impl
except ImportError as exc:
    from navig.plugins.require import command_import_error
    raise command_import_error(
        exc, plugin="navig-nope", module="navig_nope.commands.thing", capability="`navig nope`"
    )
'''


@pytest.fixture
def missing_plugin(monkeypatch, tmp_path):
    (tmp_path / "nope_shim.py").write_text(SHIM, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(registration._EXTERNAL_CMD_MAP, "nope", ("nope_shim", "app"))
    warnings: list[str] = []
    monkeypatch.setattr(registration.logger, "warning", lambda msg, *a: warnings.append(msg % a))
    return warnings


def test_a_typed_command_reaches_main_with_the_install_line(missing_plugin, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["navig", "nope", "status"])
    with pytest.raises(PluginRequired) as exc:
        registration._register_external_commands(target_app=typer.Typer())
    assert exc.value.hint == "navig store install pip:navig-nope"


def test_listing_every_command_skips_it_quietly(missing_plugin):
    registration._try_register_one(typer.Typer(), "nope", set())
    assert missing_plugin == []


def test_a_broken_installed_plugin_is_still_reported(missing_plugin, monkeypatch):
    """The plugin is there and one of ITS imports fails: "install it" would be wrong advice."""
    for name in ("navig_nope", "navig_nope.commands"):
        package = types.ModuleType(name)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, name, package)
    cause = ModuleNotFoundError("No module named 'httpx2'", name="httpx2")
    assert command_import_error(
        cause, plugin="navig-nope", module="navig_nope.commands.thing", capability="x"
    ) is cause
    monkeypatch.setitem(registration._EXTERNAL_CMD_MAP, "nope", ("json", "no_such_attr"))
    registration._try_register_one(typer.Typer(), "nope", set(), requested=True)
    assert len(missing_plugin) == 1 and "nope" in missing_plugin[0]
