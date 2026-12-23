"""macOS memory figures use the page size ``vm_stat`` reports (16 KiB on Apple Silicon)."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from navig.platform import sysinfo

_AWK = shutil.which("awk")

_VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               65536.
Pages active:                             32768.
Pages wired down:                         32768.
"""


@pytest.mark.skipif(_AWK is None, reason="the commands are awk programs")
@pytest.mark.parametrize("key", ["memory_used", "memory_free"])
def test_memory_uses_the_reported_page_size(key: str) -> None:
    program = sysinfo._MACOS[key].split("awk '", 1)[1].rsplit("'", 1)[0]
    result = subprocess.run(
        [_AWK, program], input=_VM_STAT, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "1.0G"
