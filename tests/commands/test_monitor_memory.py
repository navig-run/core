"""A failed swap probe must not erase the RAM reading.

On Windows ``psutil.swap_memory()`` reads the paging-file performance counter, which a
service account (the CI runner's) may not be able to open. RAM and swap used to share one
``try``, so that failure returned ``ram=None`` and ``mem_pct`` vanished from every local
resource sample on such an account.
"""

from __future__ import annotations

import pytest

from navig.commands import monitor


def test_ram_survives_a_swap_probe_that_raises(monkeypatch) -> None:
    if not monitor._psutil_available():
        pytest.skip("psutil not installed")

    def _denied():
        raise PermissionError("paging file counter unavailable")

    monkeypatch.setattr(monitor.psutil, "swap_memory", _denied)
    info = monitor.get_memory_info()
    assert info["ram"] is not None
    assert 0.0 <= info["ram"]["percent"] <= 100.0
    assert info["swap"] is None
