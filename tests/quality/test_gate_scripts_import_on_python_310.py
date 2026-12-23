"""The gate's TOML-reading scripts import on Python 3.10, which core still supports.

`scripts/ci-local.mjs` falls back to `py -3.10` / `python3.10`, and core declares
`requires-python = ">=3.10"`, but these scripts did a bare `import tomllib` (3.11+) at module
scope: on a 3.10-only machine every one of those gate steps died with ModuleNotFoundError
before checking anything. Each now falls back to `tomli` -- a core dependency on 3.10.

Simulated here by making `tomllib` unimportable and offering the real parser as `tomli`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

GATE_TOML_SCRIPTS = (
    "scripts/check_plugins_publishable.py",
    "scripts/check_plugin_core_floor.py",
    "scripts/check_plugin_version_drift.py",
    "scripts/gen_command_providers.py",
    "scripts/gen_plugin_catalog.py",
    "scripts/gen_plugin_registry.py",
)

# Import (never run) the script with `tomllib` blocked the way 3.10 lacks it.
_PROBE = """
import runpy, sys
import tomllib as real
sys.modules["tomllib"] = None   # `import tomllib` now raises ModuleNotFoundError
sys.modules["tomli"] = real     # what a 3.10 install has instead
ns = runpy.run_path(sys.argv[1], run_name="not_main")
assert ns["tomllib"] is real, ns.get("tomllib")
print("imported")
"""


@pytest.mark.parametrize("rel", GATE_TOML_SCRIPTS)
def test_script_imports_without_tomllib(rel: str) -> None:
    script = REPO / rel
    assert script.is_file(), rel
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(script)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(REPO),
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "imported" in proc.stdout
