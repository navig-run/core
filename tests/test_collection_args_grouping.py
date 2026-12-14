"""No directory conftest's autouse fixture may detach in a gate-shaped collection.

Measured on pytest 9.1.1 with ``--import-mode=importlib`` (2026-12-14): a file directly
under ``tests/`` placed BETWEEN two files of one directory on the command line —
``tests/llm/a.py tests/test_x.py tests/llm/b.py`` — strips that directory conftest's
autouse fixtures from every item collected after it. All 11 autouse fixtures in the 9
directory conftests detached that way, among them the auth-store, claim-store,
client-link and telegram state isolation. The land gate passes a RANKED file list, which
produces exactly that order; it is how ``tests/agent/conftest.py``'s executor reset
reached 0 of 269 items and blocked lands for seven weeks (#2136).

``tests/conftest.py::_group_collection_args_by_directory`` sorts the arguments so each
directory subtree is contiguous. This guard discovers every directory conftest that
defines an autouse fixture (a new one is covered automatically), builds the sandwich
for each in ONE collect-only subprocess, and fails if any collected item is missing a
fixture its ancestor conftests declare.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

CORE_ROOT = Path(__file__).resolve().parents[1]
TESTS = CORE_ROOT / "tests"
# Any file directly under tests/ works as the interloper; this one is cheap to collect.
INTERLOPER = "tests/test_collection_args_grouping.py"

_AUTOUSE = re.compile(
    r"@pytest\.fixture\([^)]*autouse\s*=\s*True[^)]*\)\s*\n\s*(?:async\s+)?def\s+(\w+)",
    re.S,
)

_PROBE_PLUGIN = (
    textwrap.dedent(
        """
    import re
    from pathlib import Path

    _AUTOUSE = re.compile(%r, re.S)

    def pytest_collection_modifyitems(session, config, items):
        tests_dir = Path(str(config.rootpath)).resolve() / "tests"
        cache = {}
        for item in items:
            d = Path(str(item.path)).resolve().parent
            while d != tests_dir and tests_dir in d.parents:
                conftest = d / "conftest.py"
                if conftest.is_file():
                    if conftest not in cache:
                        cache[conftest] = set(
                            _AUTOUSE.findall(conftest.read_text(encoding="utf-8"))
                        )
                    for name in sorted(cache[conftest]):
                        if name not in item.fixturenames:
                            print(f"DETACHED {name} {item.nodeid}")
                d = d.parent
        print(f"PROBED {len(items)}")
    """
    )
    % _AUTOUSE.pattern
)


def _autouse_directories() -> list[Path]:
    found = []
    for conftest in sorted(TESTS.rglob("conftest.py")):
        if conftest.parent == TESTS or "__pycache__" in conftest.parts:
            continue
        if _AUTOUSE.search(conftest.read_text(encoding="utf-8")):
            found.append(conftest.parent)
    return found


def _sandwich_for(directory: Path) -> list[str]:
    files = sorted(directory.glob("test_*.py"))
    if len(files) < 2:
        return []
    rel = [f.relative_to(CORE_ROOT).as_posix() for f in files[:2]]
    return [rel[0], INTERLOPER, rel[1]]


def test_the_directory_conftests_with_autouse_fixtures_are_found() -> None:
    """Vacuity floor: the discovery must see the conftests measured on 2026-12-14."""
    names = {d.name for d in _autouse_directories()}
    assert {"gateway", "llm", "providers", "service", "telegram"} <= names, names


def test_the_arguments_are_grouped_by_directory() -> None:
    from types import SimpleNamespace

    from tests.conftest import _group_collection_args_by_directory

    args = [
        "tests/llm/test_b.py",
        "tests/test_x.py",
        "tests/llm/test_a.py::TestA::test_one",
        "tests/gateway/test_c.py",
        "tests/llm/test_a.py::TestA::test_zero",
    ]
    config = SimpleNamespace(args=list(args), invocation_params=SimpleNamespace(dir=CORE_ROOT))
    _group_collection_args_by_directory(config)

    assert config.args == [
        "tests/gateway/test_c.py",
        "tests/llm/test_a.py::TestA::test_one",
        "tests/llm/test_a.py::TestA::test_zero",
        "tests/llm/test_b.py",
        "tests/test_x.py",
    ]


@pytest.mark.integration
def test_no_autouse_fixture_detaches_in_a_sandwiched_collection(tmp_path: Path) -> None:
    selection: list[str] = []
    for directory in _autouse_directories():
        selection += _sandwich_for(directory)
    assert len(selection) >= 15, f"too few sandwiches to prove anything: {selection}"

    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / "_autouse_probe.py").write_text(_PROBE_PLUGIN, encoding="utf-8")

    env = dict(os.environ)
    # Pin the subprocess to THIS tree: the editable install may resolve `navig` to the
    # main checkout, which would validate main's conftest instead of the change under test.
    env["PYTHONPATH"] = os.pathsep.join([str(CORE_ROOT), str(plugin_dir)])
    home = tmp_path / "home"
    home.mkdir()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["NAVIG_CONFIG_DIR"] = str(home / ".navig")
    env["NAVIG_DATA_DIR"] = str(tmp_path / "data")
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "_autouse_probe",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            *selection,
        ],
        cwd=CORE_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    output = proc.stdout + proc.stderr

    assert proc.returncode == 0, f"collection failed\n{output[-4000:]}"
    probed = re.search(r"PROBED (\d+)", output)
    assert probed and int(probed.group(1)) > 0, f"the probe never ran\n{output[-4000:]}"
    detached = [line for line in output.splitlines() if line.startswith("DETACHED")]
    assert not detached, (
        "A directory conftest's autouse fixture detached in a gate-shaped collection — "
        "those tests run without their isolation. tests/conftest.py must keep "
        "_group_collection_args_by_directory in pytest_configure.\n" + "\n".join(detached[:40])
    )
