"""A long-lived TriggerManager sees edits another manager wrote to triggers.yaml.

The proactive engine holds one TriggerManager for the daemon's lifetime while the
Deck routes (and the CLI) build fresh ones per request. `_ensure_loaded` used to load
only once, so the engine kept firing the stale definitions after a Deck edit until
the daemon restarted.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration


def _mgr(tmp_path):
    from navig.commands.triggers import TriggerManager

    return TriggerManager(config_manager=SimpleNamespace(global_config_dir=str(tmp_path)))


def _trigger(tid):
    from navig.commands.triggers import ActionType, Trigger, TriggerAction, TriggerType

    return Trigger(
        id=tid,
        name=f"probe {tid}",
        type=TriggerType.MANUAL,
        actions=[TriggerAction(type=ActionType.NOTIFY, target="console")],
    )


def test_a_live_manager_picks_up_another_managers_writes(tmp_path):
    live = _mgr(tmp_path)
    assert live.add_trigger(_trigger("t1")) is True
    assert [t.id for t in live.list_triggers()] == ["t1"]

    editor = _mgr(tmp_path)
    assert editor.add_trigger(_trigger("t2")) is True
    assert editor.remove_trigger("t1") is True

    assert [t.id for t in live.list_triggers()] == ["t2"]
    assert live.get_trigger("t1") is None


def test_own_writes_do_not_force_a_reload(tmp_path, monkeypatch):
    mgr = _mgr(tmp_path)
    assert mgr.add_trigger(_trigger("t1")) is True
    mgr.list_triggers()

    loads: list[int] = []
    real = mgr._load_triggers
    monkeypatch.setattr(mgr, "_load_triggers", lambda: loads.append(1) or real())
    assert mgr.add_trigger(_trigger("t2")) is True
    mgr.list_triggers()
    assert loads == []
