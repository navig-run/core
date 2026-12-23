"""``scripts/gen_plugin_catalog.py`` — the plugin card names the version its PyPI link installs.

Regression target: navig-telegram's card read ``v0.1.1 · [PyPI](…)`` while the catalog
recorded ``published: "0.1.0"`` — the link installed an older package than the version
(and command surface) the card advertised. When the tree's version is ahead of PyPI the
card must name the published version too.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "gen_plugin_catalog.py"


@pytest.fixture(scope="module")
def gen():
    if not _SCRIPT.is_file():  # pragma: no cover
        pytest.skip(f"{_SCRIPT} not present")
    spec = importlib.util.spec_from_file_location("_gen_plugin_catalog", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_gen_plugin_catalog"] = module
    spec.loader.exec_module(module)
    return module


def _plugin(**over) -> dict:
    p = {
        "dir": "navig-telegram",
        "name": "navig-telegram",
        "kind": "pypi",
        "version": "0.1.1",
        "published": "0.1.1",
        "pitch": "Telegram surface for navig",
        "extra": None,
        "verbs": [],
        "standalone_cli": [],
        "requires_navig": True,
        "demo": None,
        "commands": [],
    }
    p.update(over)
    return p


def _status_line(card: str) -> str:
    return next(line for line in card.splitlines() if "**A navig extension**" in line)


def test_a_card_ahead_of_pypi_names_the_published_version(gen):
    line = _status_line(gen.card(_plugin(version="0.1.1", published="0.1.0")))
    assert "v0.1.0" in line, line
    assert "v0.1.1 · [PyPI]" not in line, "the link must not read as installing the tree's version"
    assert "unreleased" in line


def test_a_released_version_reads_as_before(gen):
    line = _status_line(gen.card(_plugin()))
    assert line.endswith("v0.1.1 · [PyPI](https://pypi.org/project/navig-telegram/)"), line


def test_an_unpublished_plugin_still_says_so(gen):
    line = _status_line(gen.card(_plugin(published=None)))
    assert "not on PyPI yet" in line, line
