"""Trigger enable/disable exit codes and the manual-fire status contract.

- ``trigger enable|disable <unknown>`` is a usage error (exit 2), like ``show`` and
  ``remove`` — not a generic operation failure (exit 1).
- Manually firing a DISABLED trigger must not silently re-arm it: ``_execute_trigger``
  used to save ``status = ENABLED`` unconditionally after the actions ran.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import typer

pytestmark = pytest.mark.integration


def _mgr(tmp_path):
    from navig.commands.triggers import TriggerManager

    return TriggerManager(config_manager=SimpleNamespace(global_config_dir=str(tmp_path)))


def _trigger(tid="t1"):
    from navig.commands.triggers import ActionType, Trigger, TriggerAction, TriggerType

    return Trigger(
        id=tid,
        name="probe",
        type=TriggerType.MANUAL,
        actions=[TriggerAction(type=ActionType.NOTIFY, target="console")],
    )


@pytest.mark.parametrize("verb", ["enable_trigger", "disable_trigger"])
def test_unknown_trigger_id_is_a_usage_error(tmp_path, monkeypatch, verb):
    import navig.commands.triggers as triggers

    mgr = _mgr(tmp_path)
    monkeypatch.setattr(triggers, "_readable_manager", lambda: mgr)

    with pytest.raises(typer.Exit) as exc:
        getattr(triggers, verb)("nope")
    assert exc.value.exit_code == 2


@pytest.mark.parametrize("verb", ["enable_trigger", "disable_trigger"])
def test_known_trigger_write_failure_is_still_exit_1(tmp_path, monkeypatch, verb):
    import navig.commands.triggers as triggers

    mgr = _mgr(tmp_path)
    assert mgr.add_trigger(_trigger()) is True
    monkeypatch.setattr(triggers, "_readable_manager", lambda: mgr)
    monkeypatch.setattr(mgr, "update_trigger", lambda _t: False)

    with pytest.raises(typer.Exit) as exc:
        getattr(triggers, verb)("t1")
    assert exc.value.exit_code == 1


def test_manual_fire_keeps_a_disabled_trigger_disabled(tmp_path):
    from navig.commands.triggers import TriggerStatus

    mgr = _mgr(tmp_path)
    assert mgr.add_trigger(_trigger()) is True
    assert mgr.disable_trigger("t1") is True

    result = mgr.fire_trigger("t1", dry_run=False)
    assert result is not None

    reloaded = _mgr(tmp_path).get_trigger("t1")
    assert reloaded.status == TriggerStatus.DISABLED
    assert reloaded.fire_count == 1


def test_manual_fire_of_an_enabled_trigger_stays_enabled(tmp_path):
    from navig.commands.triggers import TriggerStatus

    mgr = _mgr(tmp_path)
    assert mgr.add_trigger(_trigger()) is True

    assert mgr.fire_trigger("t1", dry_run=False) is not None
    assert _mgr(tmp_path).get_trigger("t1").status == TriggerStatus.ENABLED
