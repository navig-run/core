"""`scripts/check-command-metadata.py` checks the plugins THIS tree owns, installed or not.

The gate built the manifest from the installed ``navig.commands`` entry points only, minus
the plugins the operator disabled. A contributor with just ``core[dev]`` installed (or the
plugin switched off) therefore got ``[ok] command metadata valid`` for an in-tree plugin
command whose summary errors the whole manifest test suite.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "check-command-metadata.py"

_LONG = "Collect " + "every single thing " * 8  # well past the 100-char summary cap


def _fixture_tree(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "tree"
    (root / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, root / "scripts" / SCRIPT.name)
    plugin = root / "plugins" / "navig-zzfixture"
    pkg = plugin / "navig_zzfixture_cmd"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "cli.py").write_text(
        "import typer\n\n"
        "app = typer.Typer(help='Fixture plugin.')\n\n\n"
        "@app.command('collect')\n"
        "def collect() -> None:\n"
        f"    {_LONG!r}\n",
        encoding="utf-8",
    )
    (plugin / "pyproject.toml").write_text(
        "[project]\n"
        'name = "navig-zzfixture"\n'
        'version = "0.0.1"\n\n'
        '[project.entry-points."navig.commands"]\n'
        'zzfixture = "navig_zzfixture_cmd.cli:app"\n',
        encoding="utf-8",
    )
    return root, plugin


def test_an_uninstalled_in_tree_plugin_is_still_validated(tmp_path: Path) -> None:
    root, plugin = _fixture_tree(tmp_path)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(REPO / "core"), str(plugin)]),
        "NAVIG_CONFIG_DIR": str(tmp_path / "config"),
        "NAVIG_DATA_DIR": str(tmp_path / "data"),
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / SCRIPT.name)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=300,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 1, out
    assert "zzfixture collect: summary exceeds 100 chars" in out
