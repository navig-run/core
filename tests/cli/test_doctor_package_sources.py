"""doctor must say when installed navig code cannot be traced to a checkout or an index.

Measured on the operator's workstation 2026-12-10: 37 of 46 navig packages had been
installed from folders under the temp dir (a bulk install, other sessions' scratchpads)
and 9 from folders that no longer existed. A peer's scratch ``navig-browser`` — same
version number, thousands of lines off main — made every ``navig cdp`` on the machine run
unreviewed code, and pixel baselines drifted with no code change. Nothing said so.

The distributions are faked (``importlib.metadata.distributions``), so the machine's
real install never enters the result.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import navig.commands.doctor as doc


class _Dist:
    def __init__(self, name: str, direct_url: dict | str | None):
        self.metadata = {"Name": name}
        self._raw = direct_url if isinstance(direct_url, str) or direct_url is None else json.dumps(direct_url)

    def read_text(self, filename: str):
        return self._raw if filename == "direct_url.json" else None


def _file_url(path: Path) -> str:
    return path.resolve().as_uri()


def _with(monkeypatch, *dists, leftovers=()):
    monkeypatch.setattr(doc, "_pip_leftover_dirs", lambda: list(leftovers))
    import importlib.metadata as md

    monkeypatch.setattr(md, "distributions", lambda: list(dists))


def test_a_temp_folder_install_is_flagged(monkeypatch):
    scratch = Path(tempfile.gettempdir()) / "navig-plugins-install" / "navig-ahk"
    _with(monkeypatch, _Dist("navig-ahk", {"url": _file_url(scratch), "dir_info": {}}))
    assert doc._package_source_findings() == [("navig-ahk", "temporary", doc._short_path(str(scratch.resolve())))]


def test_a_scratchpad_outside_the_temp_dir_is_still_temporary(monkeypatch, tmp_path):
    pad = tmp_path / "scratchpad" / "nb-src" / "plugins" / "navig-browser"
    pad.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "elsewhere"))
    _with(monkeypatch, _Dist("navig-browser", {"url": _file_url(pad), "dir_info": {}}))
    ((name, kind, _),) = doc._package_source_findings()
    assert (name, kind) == ("navig-browser", "temporary")


def test_a_source_that_no_longer_exists_is_gone(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "temp"))
    gone = tmp_path / "worktrees" / "removed" / "plugins" / "navig-email"
    _with(monkeypatch, _Dist("navig-email", {"url": _file_url(gone), "dir_info": {}}))
    ((name, kind, _),) = doc._package_source_findings()
    assert (name, kind) == ("navig-email", "gone")


def test_a_live_checkout_an_index_install_an_editable_and_other_packages_pass(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "temp"))
    checkout = tmp_path / "navig" / "plugins" / "navig-tasks"
    checkout.mkdir(parents=True)
    _with(
        monkeypatch,
        _Dist("navig-tasks", {"url": _file_url(checkout), "dir_info": {}}),
        _Dist("navig-games", None),  # PyPI: no direct_url.json
        _Dist("navig", {"url": _file_url(tmp_path / "gone"), "dir_info": {"editable": True}}),
        _Dist("requests", {"url": _file_url(tmp_path / "gone"), "dir_info": {}}),  # not ours
    )
    assert doc._package_source_findings() == []
    (row,) = doc.check_package_sources()
    assert row[1] is True and "traces to a checkout or an index" in row[2]


def test_an_unreadable_record_is_reported(monkeypatch):
    _with(monkeypatch, _Dist("navig-tv", "{not json"))
    assert doc._package_source_findings() == [("navig-tv", "unreadable", "")]


def test_rows_aggregate_per_kind_and_are_warnings_not_failures(monkeypatch):
    scratch = Path(tempfile.gettempdir()) / "bulk"
    dists = [_Dist(f"navig-p{i}", {"url": _file_url(scratch / f"navig-p{i}"), "dir_info": {}}) for i in range(6)]
    _with(monkeypatch, *dists, leftovers=[Path("C:/site/~avig"), Path("C:/site/~avig-3.33.0.dist-info")])
    rows = doc.check_package_sources()
    assert len(rows) == 2  # one per kind + leftovers — never one per package
    temp, left = rows
    assert temp[0] == doc._WARN and temp[1] is False
    assert "6 installed from a temporary folder" in temp[2] and "+2 more" in temp[2]
    assert "pip install --no-deps" in temp[2]
    assert left[0] == doc._WARN and "2 half-uninstalled folder(s)" in left[2] and "~avig" in left[2]


def test_could_not_inspect_is_never_green(monkeypatch):
    def boom():
        raise RuntimeError("metadata unreadable")

    monkeypatch.setattr(doc, "_package_source_findings", boom)
    (row,) = doc.check_package_sources()
    assert row[1] is False and row[0] == doc._WARN and "could not inspect" in row[2]


def test_a_wheel_staged_as_navig_main_sha_traces_to_main_even_after_its_folder_is_gone(monkeypatch):
    # The brain's documented ship route (docs/dev/outpost-brain-update.md) stages wheels in
    # /tmp/navig-main-<sha> and deletes the folder afterwards. Measured 2026-12-19: doctor
    # called 12 such wheels "not traceable to main" and advised a checkout reinstall —
    # exactly what the procedure forbids on a host that runs no checkout.
    stage = Path(tempfile.gettempdir()) / "navig-main-6e3e8ec8bf"
    _with(
        monkeypatch,
        _Dist("navig", {"url": _file_url(stage / "navig-3.34.0-py3-none-any.whl"), "archive_info": {}}),
        _Dist("navig-router", {"url": _file_url(stage / "navig_router-0.1.0-py3-none-any.whl"), "archive_info": {}}),
    )
    assert sorted(doc._package_source_findings()) == [
        ("navig", "main-build", "6e3e8ec8bf"),
        ("navig-router", "main-build", "6e3e8ec8bf"),
    ]
    (row,) = doc.check_package_sources()
    assert row[1] is True
    assert "2 built from main at 6e3e8ec8bf" in row[2]


def test_main_builds_do_not_hide_a_real_temp_install_and_the_advice_names_both_routes(monkeypatch):
    tmp = Path(tempfile.gettempdir())
    _with(
        monkeypatch,
        _Dist("navig", {"url": _file_url(tmp / "navig-main-6e3e8ec8bf" / "navig.whl"), "archive_info": {}}),
        _Dist("navig-vault", {"url": _file_url(tmp / "navig_vault-0.14.2-py3-none-any.whl"), "archive_info": {}}),
    )
    (row,) = doc.check_package_sources()
    assert row[1] is False and row[0] == doc._WARN
    assert "1 installed from a temporary folder" in row[2] and "(navig-vault)" in row[2]
    assert "navig, " not in row[2]  # the main build is not listed as untraceable
    assert "/tmp/navig-main-<sha>" in row[2] and "pip install --no-deps" in row[2]


def test_a_folder_that_only_looks_like_a_main_build_is_still_temporary(monkeypatch):
    _with(
        monkeypatch,
        _Dist("navig-ahk", {"url": _file_url(Path(tempfile.gettempdir()) / "navig-main-src" / "navig-ahk"), "dir_info": {}}),
    )
    ((name, kind, _),) = doc._package_source_findings()
    assert (name, kind) == ("navig-ahk", "temporary")
