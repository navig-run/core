"""The shipped plugin surfaces must stay honest about what this repo actually ships.

`navig doctor` reports drift as informational only (a user can't regenerate the
release map, and third-party plugins are legitimately absent from it), so the
FIRST-PARTY invariants are enforced here at build/test time instead:

1. Freshness — if a plugin under `plugins/` adds/renames a `navig.commands` entry
   point, `test_command_providers_map_is_fresh` fails until
   `scripts/gen_command_providers.py` is re-run and committed.

2. Shipped-only — a generated surface may only document plugin directories at least one
   file of which is in this checkout's index. A directory the filesystem has and no
   commit has (never `git add`-ed, an editable checkout of another worktree, a package
   pip-installed from PyPI into this interpreter) cannot be reproduced by anyone else: a
   clean clone regenerates fewer rows than it finds committed so the freshness gate fails
   on files nobody touched, and the catalog and registry advertise an install that does
   not exist. Measured 2026-10-28: six plugin dirs (`navig-leaks`, `navig-disk`,
   `navig-display`, `navig-domain-audit`, `navig-exif`, `navig-proc`) were untracked —
   invisible because `.git/info/exclude` carries `/plugins/`, which also blinds the
   `git status ?? plugins/<dir>/` diagnostic #2040 was written from — while their rows
   were already baked into all three committed surfaces.

Both checks are read-only: nothing here writes into `plugins/`, because a test that
mutates the shared tree is a hazard to every session running beside it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[3]  # core/tests/cli/ -> repo root
GENERATOR = REPO_ROOT / "scripts" / "gen_command_providers.py"
PLUGINS_DIR = REPO_ROOT / "plugins"
CATALOG = PLUGINS_DIR / "catalog.json"
REGISTRY = REPO_ROOT / "registry" / "plugins" / "registry.json"
PROVIDERS = REPO_ROOT / "core" / "navig" / "data" / "command_providers.json"

# Enough real entries that the shipped-only check cannot pass by finding nothing to compare.
_FLOOR = 10


@pytest.mark.skipif(
    not GENERATOR.exists() or not PLUGINS_DIR.exists(),
    reason="monorepo layout (scripts/ + plugins/) not present in this checkout",
)
def test_command_providers_map_is_fresh():
    result = subprocess.run(
        [sys.executable, str(GENERATOR), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "command_providers.json is stale vs plugins/*/pyproject.toml — run "
        "`python scripts/gen_command_providers.py` and commit.\n"
        f"{result.stdout}\n{result.stderr}"
    )


def _shipped_plugin_dirs() -> set[str] | None:
    """`plugins/<name>/` holding at least one file in this checkout's index.

    ``None`` when git cannot answer (an sdist, a tarball) — then there is no commit to
    scope to and skipping is the only honest outcome. ``GIT_*`` is stripped so a run
    inside a commit cannot answer for the wrong tree.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--", "plugins"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    shipped: set[str] = set()
    for entry in proc.stdout.split("\0"):
        if not entry.startswith("plugins/"):
            continue
        rest = entry[len("plugins/"):]
        # git tracks files, never directories — a bare name is `plugins/README.md`
        # or `plugins/catalog.json`, not a plugin.
        if "/" in rest:
            shipped.add(rest.split("/", 1)[0])
    return shipped


def _shipped_packages(shipped: set[str]) -> set[str]:
    """Directory names plus the distribution names declared inside them.

    The provider map records ``project.name``, which is usually but not always the
    directory name, so both spellings count as shipped.
    """
    packages = set(shipped)
    for name in sorted(shipped):
        pyproject = PLUGINS_DIR / name / "pyproject.toml"
        if pyproject.is_file():
            try:
                data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            declared = data.get("project", {}).get("name")
            if isinstance(declared, str) and declared:
                packages.add(declared)
        package_json = PLUGINS_DIR / name / "package.json"
        if package_json.is_file():
            try:
                declared = json.loads(package_json.read_text(encoding="utf-8")).get("name")
            except (OSError, ValueError):
                continue
            if isinstance(declared, str) and declared:
                packages.add(declared)
    return packages


@pytest.mark.skipif(
    not CATALOG.exists() or not REGISTRY.exists() or not PROVIDERS.exists(),
    reason="monorepo layout (the three generated plugin surfaces) not present",
)
def test_surfaces_document_only_plugins_a_commit_ships():
    shipped = _shipped_plugin_dirs()
    if shipped is None:
        pytest.skip("not a git checkout — there is no commit to scope plugins to")
    assert len(shipped) >= _FLOOR, (
        f"only {len(shipped)} plugin dirs have tracked files — the comparison below "
        "would be comparing against a near-empty index, which proves nothing"
    )
    packages = _shipped_packages(shipped)

    offenders: list[str] = []

    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    catalog_dirs = [entry["dir"] for entry in catalog["plugins"]]
    assert len(catalog_dirs) >= _FLOOR, f"catalog lists only {len(catalog_dirs)} plugins"
    offenders += [
        f"plugins/catalog.json -> {dir_name}"
        for dir_name in catalog_dirs
        if dir_name not in shipped
    ]

    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    # registry entries carry `id` = directory name minus the `navig-` prefix (the
    # generator sets it from the directory itself), so it reconstructs exactly.
    registry_ids = [entry["id"] for entry in registry["plugins"]]
    assert len(registry_ids) >= _FLOOR, f"registry lists only {len(registry_ids)} plugins"
    offenders += [
        f"registry/plugins/registry.json -> navig-{entry_id}"
        for entry_id in registry_ids
        if f"navig-{entry_id}" not in shipped
    ]

    providers = json.loads(PROVIDERS.read_text(encoding="utf-8"))
    commands = {
        cmd: meta for cmd, meta in providers["commands"].items() if "alias_of" not in meta
    }
    assert len(commands) >= _FLOOR, f"provider map has only {len(commands)} commands"
    offenders += [
        f"core/navig/data/command_providers.json -> `navig {cmd}` ({meta['plugin']})"
        for cmd, meta in sorted(commands.items())
        if meta.get("plugin") and meta["plugin"] not in packages
    ]

    assert not offenders, (
        "these generated surfaces document plugins no commit ships — a clean clone "
        "cannot regenerate them, and the catalog/registry advertise an install that "
        "does not exist:\n  " + "\n  ".join(offenders) + "\n"
        "Either `git add` the plugin and re-run `npm run regen`, or drop it. "
        "scripts/_tracked_scope.py is what keeps the three generators honest."
    )
