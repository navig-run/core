"""The Windows speed settings: what changes, and that undo gives back exactly what was there."""

from __future__ import annotations

import json

import pytest

from navig.platform import perf_tuner as perf

BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
MASK = bytes([0x9E, 0x3E, 0x07, 0x80, 0x12, 0, 0, 0])


class Machine:
    """A Windows PC in memory: registry values by setting id, and power plans."""

    def __init__(self) -> None:
        self.values = {
            "ntfs_cache": None,
            "paging_executive": 0,
            "gpu_scheduling": 1,
            "visual_effects": 1,
            "window_animation": "1",
            "menu_animation": MASK,
        }
        self.plans = {BALANCED: "Balanced"}
        self.active = BALANCED
        self.broken: set[str] = set()
        self.admin = True

    def write(self, setting, value) -> None:
        if setting.id in self.broken:
            raise PermissionError("Access is denied")
        self.values[setting.id] = value

    def powercfg(self, *args: str) -> str:
        if args[0] == "/duplicatescheme":
            self.plans[args[2]] = "Ultimate Performance"
        elif args[0] == "/setactive":
            if args[1] not in self.plans:
                raise perf.TuneupError("The power scheme does not exist")
            self.active = args[1]
        elif args[0] == "/list":
            return "\n".join(f"Power Scheme GUID: {i}  ({n})" for i, n in self.plans.items())
        return f"Power Scheme GUID: {self.active}  ({self.plans[self.active]})"

    def state(self) -> tuple:
        return dict(self.values), self.active


@pytest.fixture
def pc(monkeypatch, tmp_path):
    machine = Machine()
    monkeypatch.setattr(perf.capabilities, "is_windows", lambda: True)
    monkeypatch.setattr(perf, "_read", lambda s: machine.values[s.id])
    monkeypatch.setattr(perf, "_write", machine.write)
    monkeypatch.setattr(perf, "_powercfg", machine.powercfg)
    monkeypatch.setattr(perf, "_is_admin", lambda: machine.admin)
    monkeypatch.setattr(perf, "_memory_file", lambda: tmp_path / "perf" / "before.json")
    return machine


def _status(changes) -> dict[str, str]:
    return {c.id: c.status for c in changes}


def test_looking_and_previewing_change_nothing(pc, tmp_path):
    before = pc.state()
    assert not any(f.good for f in perf.scan())
    assert set(_status(perf.apply(dry_run=True)).values()) == {"preview"}
    assert pc.state() == before
    assert not (tmp_path / "perf").exists()


def test_apply_then_revert_gives_back_exactly_what_was_there(pc):
    before = pc.state()
    assert set(_status(perf.apply()).values()) == {"changed"}
    assert all(f.good for f in perf.scan())
    assert set(_status(perf.revert()).values()) == {"changed"}
    assert pc.state() == before
    assert perf.revert() == []


def test_a_second_apply_keeps_the_first_old_values(pc):
    before = pc.state()
    perf.apply()
    assert set(_status(perf.apply()).values()) == {"already"}
    pc.values["gpu_scheduling"] = 1  # a driver update put it back
    perf.apply()
    perf.revert()
    assert pc.state() == before


def test_the_ultimate_plan_is_copied_once(pc):
    perf.apply("power")
    perf.revert("power")
    perf.apply("power")
    assert pc.active == perf.ULTIMATE_COPY
    assert len(pc.plans) == 2


def test_only_the_animation_bits_go(pc):
    perf.apply("fx")
    mask = pc.values["menu_animation"]
    assert mask == bytes([0x90]) + MASK[1:]


def test_without_administrator_the_rest_still_changes(pc):
    pc.admin = False
    got = _status(perf.apply())
    failed = {i for i, status in got.items() if status == "failed"}
    assert failed == {"ntfs_cache", "paging_executive", "gpu_scheduling"}
    assert pc.values["gpu_scheduling"] == 1
    assert pc.values["window_animation"] == "0"


def test_a_change_that_fails_leaves_nothing_to_put_back(pc, tmp_path):
    pc.broken = {"visual_effects"}
    changes = {c.id: c for c in perf.apply("fx")}
    assert changes["visual_effects"].status == "failed"
    assert "Access is denied" in changes["visual_effects"].detail
    assert changes["window_animation"].status == "changed"
    kept = json.loads((tmp_path / "perf" / "before.json").read_text(encoding="utf-8"))
    assert set(kept) == {"window_animation", "menu_animation"}


def test_one_target_leaves_the_others_alone(pc):
    perf.apply()
    perf.revert("gpu")
    assert pc.values["gpu_scheduling"] == 1
    assert pc.values["paging_executive"] == 1


def test_an_unreadable_memory_file_stops_before_any_change(pc, tmp_path, monkeypatch):
    perf.apply("fx")
    before = pc.state()

    def locked(path):
        raise PermissionError("locked by another program")

    monkeypatch.setattr("navig.core.json_io.read_text_retrying", locked)
    for change in (perf.apply, perf.revert):
        with pytest.raises(perf.TuneupError, match="cannot read the earlier settings"):
            change()
    assert pc.state() == before


def test_a_damaged_memory_file_is_kept_aside(pc, tmp_path):
    folder = tmp_path / "perf"
    folder.mkdir()
    (folder / "before.json").write_text("{not json", encoding="utf-8")
    assert perf.revert() == []
    assert [f.read_text(encoding="utf-8") for f in folder.glob("*corrupt*")] == ["{not json"]


def test_unknown_target_and_other_systems_are_refused(pc, monkeypatch):
    with pytest.raises(perf.TuneupError, match="unknown target"):
        perf.scan("network")
    monkeypatch.setattr(perf.capabilities, "is_windows", lambda: False)
    with pytest.raises(perf.TuneupError, match="Windows only"):
        perf.scan()
