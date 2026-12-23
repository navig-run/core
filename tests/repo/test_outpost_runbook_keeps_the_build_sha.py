"""The brain-update runbook installs from a directory that names the build commit.

Its "never ship older" check reads that commit back from the installed
``direct_url.json``, so every build, copy and install example has to carry it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_DOC = Path(__file__).resolve().parents[3] / "docs" / "dev" / "outpost-brain-update.md"


def test_every_staged_install_path_carries_the_build_sha() -> None:
    if not _DOC.is_file():
        pytest.skip("docs/ is not part of this checkout")
    blocks = re.findall(r"```bash\n(.*?)```", _DOC.read_text(encoding="utf-8"), re.S)
    commands = [line for block in blocks for line in block.splitlines()]
    staged = [c for c in commands if re.search(r"(scp|pip install|zipfile -e)\b.*\.whl", c)]
    assert staged, "the runbook lost its wheel commands"
    for command in staged:
        assert "/tmp/navig-main-$SHA/" in command, command
