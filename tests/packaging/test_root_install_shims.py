"""The install instructions must name files that exist, and the old ones must forward.

Two failures this pins, both measured 2026-10-30:

* `scripts/install.sh` and `scripts/install.ps1` were a stale "Installer (v1.0)" that
  ``cd navig-core`` — a directory that has never existed here — and then ran
  ``pip install -e '.[dev]'``. Anyone who found them got a broken install.
* `.github/instructions/navig.instructions.md` told agents to run
  ``core/scripts/install_navig_linux.sh`` and ``deploy/operational-factory``. Neither path
  exists: the installers live in ``core/installers/`` and the factory in
  ``core/deploy/operational-factory/``. An agent following the instructions hits "No such
  file or directory" and then improvises.

So: the root scripts are shims that exec the real installer, and every installer path the
instructions mention is checked against the tree.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CORE = REPO / "core"
INSTRUCTIONS = REPO / ".github" / "instructions" / "navig.instructions.md"


def _executable_lines(path: Path, markers: str) -> list[str]:
    """The lines that run, with comment lines dropped.

    The shim's comments legitimately explain the old `navig-core` bug; what must not come
    back is a command that acts on it.
    """
    keep = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(markers):
            continue
        keep.append(stripped)
    return keep


def test_the_bash_shim_forwards_to_the_real_installer():
    path = REPO / "scripts" / "install.sh"
    body = "\n".join(_executable_lines(path, "#"))
    assert "core/install.sh" in body
    assert "navig-core" not in body
    assert "pip install" not in body
    assert "exec bash" in body


def test_the_powershell_shim_forwards_to_the_real_installer():
    path = REPO / "scripts" / "install.ps1"
    body = "\n".join(_executable_lines(path, "#"))
    assert "core\\install.ps1" in body
    assert "navig-core" not in body
    assert "pip install" not in body


@pytest.mark.parametrize("relative", ["scripts/install.sh", "scripts/install.ps1"])
def test_a_shim_is_never_silently_deleted(relative):
    """A deleted shim turns an old link into a 404; the honest state is a forwarding file."""
    assert (REPO / relative).is_file(), relative


def _installer_paths_in_instructions() -> set[str]:
    text = INSTRUCTIONS.read_text(encoding="utf-8")
    found = set(re.findall(r"installers/[A-Za-z0-9_.-]+\.(?:sh|ps1|cmd)", text))
    found |= set(re.findall(r"deploy/operational-factory", text))
    return found


def test_the_instructions_name_installers_that_exist():
    paths = _installer_paths_in_instructions()
    assert paths, "the install section should name at least one installer"
    missing = [path for path in sorted(paths) if not (CORE / path).exists()]
    assert missing == [], f"instructions name paths that do not exist under core/: {missing}"


def test_the_instructions_do_not_point_at_a_scripts_directory_of_installers():
    text = INSTRUCTIONS.read_text(encoding="utf-8")
    assert "scripts/install_navig_" not in text, (
        "core/scripts/ does not exist; use core/installers/"
    )
