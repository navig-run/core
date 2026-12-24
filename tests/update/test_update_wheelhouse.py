"""Wheelhouse manifests, the release set a slot is built from, and the wheelhouse source."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from navig.update.release_set import build_spec
from navig.update.sources import SourceError, WheelhouseSource, build_source, source_manifest
from navig.update.wheelhouse import (
    WheelhouseError,
    latest_manifest,
    parse_wheel_name,
    read_manifest,
    verify,
    write_manifest,
)


def _house(root: Path, name: str, wheels: dict[str, bytes], commit: str, built_at: str):
    d = root / name
    d.mkdir(parents=True)
    for fname, data in wheels.items():
        (d / fname).write_bytes(data)
    return write_manifest(d, commit=commit, built_at=built_at)


CORE = "navig-3.35.0-py3-none-any.whl"
TG = "navig_telegram-0.1.7-py3-none-any.whl"


class TestManifest:
    def test_round_trip_is_stable(self, tmp_path):
        m = _house(tmp_path, "a", {CORE: b"core", TG: b"tg"}, "abc123def456", "2026-12-19T10:00:00+00:00")
        again = read_manifest(m.path)
        assert again.to_dict() == m.to_dict()
        # rewriting from the same files yields the same manifest (idempotent)
        assert write_manifest(m.path, commit="abc123def456", built_at=m.built_at, release_id=m.id).to_dict() == m.to_dict()
        assert again.core_version == "3.35.0"
        assert again.wheel_for("navig_telegram").file == TG
        assert again.wheel_for("navig-telegram").file == TG
        verify(again)

    def test_tampered_wheel_is_refused(self, tmp_path):
        m = _house(tmp_path, "a", {CORE: b"core"}, "abc", "2026-12-19T10:00:00+00:00")
        (m.path / CORE).write_bytes(b"evil")
        with pytest.raises(WheelhouseError, match="hash mismatch"):
            verify(read_manifest(m.path))

    def test_missing_wheel_is_refused(self, tmp_path):
        m = _house(tmp_path, "a", {CORE: b"core"}, "abc", "2026-12-19T10:00:00+00:00")
        (m.path / CORE).unlink()
        with pytest.raises(WheelhouseError, match="missing wheel"):
            verify(read_manifest(m.path))

    def test_no_core_wheel_is_refused(self, tmp_path):
        d = tmp_path / "x"
        d.mkdir()
        (d / TG).write_bytes(b"tg")
        with pytest.raises(WheelhouseError, match="no navig core wheel"):
            write_manifest(d, commit="abc")

    def test_malformed_and_future_schema(self, tmp_path):
        d = tmp_path / "x"
        d.mkdir()
        (d / "manifest.json").write_text("{not json")
        with pytest.raises(WheelhouseError, match="unreadable"):
            read_manifest(d)
        (d / "manifest.json").write_text(json.dumps({"schema": 99}))
        with pytest.raises(WheelhouseError, match="schema"):
            read_manifest(d)

    def test_latest_skips_broken_and_partial(self, tmp_path):
        _house(tmp_path, "old", {CORE: b"1"}, "aaa", "2026-12-18T10:00:00+00:00")
        new = _house(tmp_path, "new", {CORE: b"2"}, "bbb", "2026-12-19T10:00:00+00:00")
        (tmp_path / "broken").mkdir()
        (tmp_path / ".x.partial").mkdir()
        assert latest_manifest(tmp_path).id == new.id

    def test_wheel_name_parsing(self):
        assert parse_wheel_name(CORE) == ("navig", "3.35.0")
        assert parse_wheel_name("navig-3.34.0-13a770ac7-py3-none-any.whl") == ("navig", "3.34.0")
        assert parse_wheel_name("README.md") is None


class TestWheelhouseSource:
    def test_channel_selects_wheelhouse(self, tmp_path):
        src = build_source({"type": "pypi", "wheelhouse_dir": str(tmp_path)}, "wheelhouse")
        assert isinstance(src, WheelhouseSource)
        m = _house(tmp_path, "a", {CORE: b"core"}, "abc", "2026-12-19T10:00:00+00:00")
        assert src.latest_version() == "3.35.0"
        assert source_manifest(src).id == m.id

    def test_empty_and_corrupt_raise_source_errors(self, tmp_path):
        src = WheelhouseSource(root=str(tmp_path))
        with pytest.raises(SourceError, match="no wheelhouse"):
            src.latest_version()
        m = _house(tmp_path, "a", {CORE: b"core"}, "abc", "2026-12-19T10:00:00+00:00")
        (m.path / CORE).write_bytes(b"x")
        with pytest.raises(SourceError, match="failed verification"):
            src.latest_version()

    def test_version_sources_have_no_manifest(self):
        assert source_manifest(build_source({"type": "pypi"}, "stable")) is None


class TestReleaseSet:
    LIVE = [
        {"name": "navig", "version": "3.34.0", "direct_url": None},
        {"name": "navig_telegram", "version": "0.1.6",
         "direct_url": {"url": "file:///tmp/gone/navig_telegram-0.1.6-py3-none-any.whl"}},
        {"name": "navig-calendar", "version": "0.2.1", "direct_url": None},
        {"name": "rich", "version": "14.0", "direct_url": None},
    ]

    def test_pypi_pins_core_and_resolves_plugins_by_name(self):
        spec, expect = build_spec(self.LIVE, channel="stable", core_version="3.35.0")
        assert spec.packages[0] == "navig==3.35.0"
        assert "navig_telegram" in spec.packages and "navig-calendar" in spec.packages
        # Every live dist is named (unpinned), so optional extras survive the new slot.
        assert "rich" in spec.packages and "rich==14.0" not in spec.packages
        assert set(expect) == {"navig", "navig_telegram", "navig-calendar", "rich"}

    def test_optional_extras_survive_and_tooling_is_not_carried(self):
        live = [
            *self.LIVE,
            {"name": "discord.py", "version": "2.4.0", "direct_url": None},
            {"name": "twilio", "version": "9.3.0", "direct_url": None},
            {"name": "pip", "version": "24.0", "direct_url": None},
            {"name": "setuptools", "version": "70.0", "direct_url": None},
        ]
        spec, expect = build_spec(live, channel="stable", core_version="3.35.0")
        assert "discord.py" in spec.packages and "twilio" in spec.packages
        assert "discord.py" in expect and "twilio" in expect, "smoke must refuse a slot that lost them"
        assert "pip" not in spec.packages and "setuptools" not in spec.packages

    def test_wheelhouse_uses_wheel_paths_and_carries_editables(self, tmp_path):
        m = _house(tmp_path / "wh", "a", {CORE: b"c", TG: b"t"}, "abc123", "2026-12-19T10:00:00+00:00")
        editable_src = tmp_path / "navig-outpost"
        editable_src.mkdir()
        live = [*self.LIVE, {"name": "navig-outpost", "version": "0.1.0",
                             "direct_url": {"url": editable_src.as_uri(), "dir_info": {"editable": True}}}]
        spec, expect = build_spec(live, channel="wheelhouse", core_version="3.35.0", manifest=m)
        assert spec.release_id == m.id and spec.commit == "abc123"
        assert spec.packages[0] == str(m.path / CORE)
        assert str(m.path / TG) in spec.packages
        assert "navig-calendar" in spec.packages, "a plugin the wheelhouse lacks resolves by name"
        assert spec.editables == [str(editable_src)]
        assert "navig-outpost" in expect

    def test_drop_is_explicit_and_recorded(self):
        spec, expect = build_spec(self.LIVE, channel="stable", core_version="3.35.0", drop=["navig-calendar"])
        assert "navig-calendar" not in spec.packages and "navig-calendar" not in expect
        assert spec.dropped == ["navig-calendar"]

    def test_live_third_party_versions_are_preferred_unless_upgrading(self):
        spec, _ = build_spec(self.LIVE, channel="stable", core_version="3.35.0")
        assert spec.prefer == {"rich": "14.0"}, "first-party dists are never held back"
        spec, _ = build_spec(self.LIVE, channel="stable", core_version="3.35.0", upgrade_deps=True)
        assert spec.prefer == {}
