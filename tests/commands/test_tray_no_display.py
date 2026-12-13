"""The tray command must not crash where there is nothing to draw in.

Measured on a headless Linux host (2026-10-30): `navig tray start` raised
``Xlib.error.DisplayNameError: Bad display name ""`` out of the X11 backend that
``pystray`` connects to *while importing itself*, wrote a crash report, and — in the
background branch — would have printed "launched" anyway because stdout/stderr go to
/dev/null. The guard therefore has to run BEFORE the import, because the import is the
thing that touches the display.
"""

from __future__ import annotations

import sys

import pytest
from typer.testing import CliRunner

from navig.commands import tray as tray_cmd


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _headless(monkeypatch) -> None:
    """Make the host look headless on every platform.

    Unsetting ``DISPLAY`` is enough on Linux, but ``capabilities.has_display()`` answers
    ``True`` on Windows and macOS by design (there is no headless app launch there), so
    the guard this module is about would never be reached on those platforms. Patching
    the probe keeps the assertion about the *order* of the guard and the import — which
    is platform-independent — testable everywhere.
    """
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr("navig.platform.capabilities.has_display", lambda *a, **k: False)


def test_a_headless_host_is_told_it_needs_a_desktop(monkeypatch, runner):
    _headless(monkeypatch)
    monkeypatch.setattr(tray_cmd, "_is_tray_running", lambda: (False, None))

    result = runner.invoke(tray_cmd.tray_app, ["start"])

    assert result.exit_code == 1
    assert "No desktop session here" in result.output
    # The advice must name a route that works on that host.
    assert "navig deck" in result.output


def test_the_guard_runs_before_the_backend_import(monkeypatch, runner):
    """No display + a pystray whose import explodes: the message is about the display."""
    _headless(monkeypatch)
    monkeypatch.setattr(tray_cmd, "_is_tray_running", lambda: (False, None))

    class _Exploding:
        def __getattr__(self, _name):
            raise AssertionError("pystray must not be touched without a display")

    monkeypatch.setitem(sys.modules, "pystray", _Exploding())

    result = runner.invoke(tray_cmd.tray_app, ["start"])

    assert result.exit_code == 1
    assert "No desktop session here" in result.output
