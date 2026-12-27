"""``navig update rollback previous`` never leaves an unverified release live.

The manager is a stand-in (real slot swaps are POSIX-only), so this runs on every platform.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from navig.commands import update as update_cmd
from navig.update.lifecycle import UpdateEngine
from navig.update.slots import SlotError


class _Manager:
    def __init__(self, root: Path, *, restart_fails: int = 0, gate=(True, "release matches")):
        self.new, self.old = (root / "new").resolve(), (root / "old").resolve()
        for d in (self.new, self.old):
            d.mkdir()
        self.venv, self.previous = self.new, self.old
        self.restart_fails, self.gate = restart_fails, gate
        self.restarted: list[str] = []

    def layout(self):
        return "slots"

    def locked(self):
        return nullcontext()

    def previous_release(self):
        return {"release_id": self.previous.name, "version": "3.34.0"}

    def current_release(self):
        return {"release_id": self.venv.name, "version": "3.35.0"}

    def swap(self, slot):
        self.previous, self.venv = self.venv, slot

    def restart(self):
        self.restarted.append(self.venv.name)
        if len(self.restarted) <= self.restart_fails:
            raise SlotError("restart", "systemctl restart navig-agent timed out")

    def health_gate(self, _spec):
        if isinstance(self.gate, Exception):
            raise self.gate
        return self.gate


def _rollback(mgr, monkeypatch) -> int | None:
    monkeypatch.setattr(UpdateEngine, "_slot_manager", lambda self: mgr)
    return update_cmd._slot_rollback(SimpleNamespace(get=lambda *_a: {}), "previous", yes=True)


def test_healthy_previous_release_goes_live(tmp_path, monkeypatch):
    mgr = _Manager(tmp_path)
    assert _rollback(mgr, monkeypatch) == 0
    assert mgr.venv.name == "old"


@pytest.mark.parametrize(
    "knobs",
    [
        {"restart_fails": 1},
        {"gate": SlotError("exec", "health probe timed out")},
        {"gate": (False, "no answer")},
    ],
    ids=["restart-fails", "gate-raises", "gate-unhealthy"],
)
def test_any_failure_after_the_swap_restores_the_running_release(tmp_path, monkeypatch, knobs):
    mgr = _Manager(tmp_path, **knobs)
    assert _rollback(mgr, monkeypatch) == 1
    assert mgr.venv.name == "new"
    assert mgr.previous.name == "old"
    assert mgr.restarted == ["old", "new"]


def test_a_failed_restore_restart_is_said(tmp_path, monkeypatch, capsys):
    mgr = _Manager(tmp_path, restart_fails=2)
    assert _rollback(mgr, monkeypatch) == 1
    assert mgr.venv.name == "new"
    assert "restart failed too" in " ".join(capsys.readouterr().out.split())
