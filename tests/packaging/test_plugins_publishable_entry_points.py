"""`check_plugins_publishable` must judge an entry point the way the installed WHEEL sees it.

Two ways the guard used to pass a dead command:

  * the target module is on disk, but `[tool.setuptools] packages` / `packages.find`
    leaves its package out of the wheel — the source file satisfied the check while the
    built package had no such module;
  * the attribute exists only as `Runner.main` (or in a docstring), and a raw-text regex
    matched it although `module:main` cannot load.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_plugins_publishable.py"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("_publishable_guard", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_publishable_guard"] = module
    spec.loader.exec_module(module)
    return module


def _plugin(root: Path, source: str) -> Path:
    pkg = root / "navig_demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(source, encoding="utf-8")
    return root


_PROJ = {"scripts": {"navig-demo": "navig_demo.cli:main"}}


def _find(include=None, exclude=None) -> dict:
    find: dict = {}
    if include is not None:
        find["include"] = include
    if exclude is not None:
        find["exclude"] = exclude
    return {"tool": {"setuptools": {"packages": {"find": find}}}}


def test_an_entry_point_package_excluded_by_packages_find_fails(guard, tmp_path):
    pdir = _plugin(tmp_path, "def main(): ...\n")
    problems = guard._check_entry_points(pdir, _PROJ, _find(include=["navig_other*"]))
    assert any("not in the wheel" in p for p in problems), problems
    problems = guard._check_entry_points(
        pdir, _PROJ, _find(include=["navig_demo*"], exclude=["navig_demo"]))
    assert any("not in the wheel" in p for p in problems), problems


def test_an_entry_point_package_missing_from_an_explicit_list_fails(guard, tmp_path):
    pdir = _plugin(tmp_path, "def main(): ...\n")
    data = {"tool": {"setuptools": {"packages": ["navig_other"]}}}
    assert any("not in the wheel" in p for p in guard._check_entry_points(pdir, _PROJ, data))


def test_an_included_package_and_auto_discovery_pass(guard, tmp_path):
    pdir = _plugin(tmp_path, "def main(): ...\n")
    assert guard._check_entry_points(pdir, _PROJ, _find(include=["navig_demo*"])) == []
    assert guard._check_entry_points(pdir, _PROJ, {}) == []  # nothing explicit to judge


@pytest.mark.parametrize("source", [
    "class Runner:\n    def main(self): ...\n",
    "def outer():\n    main = 1\n",
    '"""Call main() to start."""\n# main = old\n',
])
def test_an_attr_that_is_not_a_module_level_binding_fails(guard, tmp_path, source):
    pdir = _plugin(tmp_path, source)
    problems = guard._check_entry_points(pdir, _PROJ, {})
    assert any("`main` is not defined" in p for p in problems), problems


@pytest.mark.parametrize("source", [
    "def main(): ...\n",
    "async def main(): ...\n",
    "main = object()\n",
    "from .app import run as main\n",
    "import sys\nif sys.platform == 'win32':\n    def main(): ...\nelse:\n    def main(): ...\n",
    "try:\n    from ._fast import main\nexcept ImportError:\n    main = None\n",
    "from .impl import *\n",                          # undecidable — not judged
    "def __getattr__(name): ...\n",                    # undecidable — not judged
])
def test_a_module_level_binding_passes(guard, tmp_path, source):
    pdir = _plugin(tmp_path, source)
    assert guard._check_entry_points(pdir, _PROJ, {}) == []
