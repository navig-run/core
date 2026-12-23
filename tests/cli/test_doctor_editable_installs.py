"""doctor must name an editable install that no longer resolves.

The class, observed three times in one day (2026-10-14): a worktree's editable
install keeps mapping a module to a directory that no longer exists; a package
mid-extraction maps a directory that exists but resolves to nothing; both stay
registered and the failure surfaces far away — ``navig <verb>`` says
"entry-point command unavailable", and ``export_registry`` silently drops the
plugin's commands from the manifest (a shrink its own ``--check`` then calls
fresh).

Path existence alone misses the second case (measured: a package whose
``__init__.py`` had not been written yet — path healthy, import dead), so the
check resolves through the live import system with ``find_spec``, which executes
nothing.
"""

from __future__ import annotations

import importlib.util

import navig.commands.doctor as doc

FINDER_TMPL = (
    "from __future__ import annotations\n"
    "MAPPING: dict[str, str] = {%r: %r}\n"
    "NAMESPACES: dict[str, list[str]] = {}\n"
)


def _write_finder(tmp_path, module: str, target: str, *, pth: bool = True):
    """A real-shaped editable finder file on this fake site dir, plus the ``.pth``
    that activates it (setuptools writes both; only the pair maps an import)."""
    stem = "__editable___" + module + "_0_1_0_finder"
    f = tmp_path / (stem + ".py")
    f.write_text(FINDER_TMPL % (module, target), encoding="utf-8")
    if pth:
        (tmp_path / ("__editable__." + module + "-0.1.0.pth")).write_text(
            f"import {stem}; {stem}.install()\n", encoding="utf-8"
        )
    return f


def test_mapping_parses_doubled_windows_paths(tmp_path, monkeypatch):
    """The finder literal holds backslash-escaped paths — literal_eval must decode them."""
    target = str(tmp_path / "navig_fake" / "navig_fake")
    _write_finder(tmp_path, "navig_fake", target)
    monkeypatch.setattr(doc.sys, "path", [str(tmp_path), *doc.sys.path])
    maps = doc._editable_mappings()
    assert ("navig_fake", target, "navig_fake") in maps, maps


def test_a_gone_target_is_named_with_its_fix(tmp_path, monkeypatch):
    gone = str(tmp_path / "deleted-worktree" / "navig_gone")
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [("navig_gone", gone, "navig_gone")])
    (finding,) = doc._editable_findings()
    name, detail = finding
    assert name == "navig_gone"
    assert "target gone" in detail
    assert "pip install -e" in detail and "pip uninstall" in detail


def test_a_partial_package_is_named_even_though_the_path_exists(tmp_path, monkeypatch):
    """The 2026-10-14 case: directory present, resolves to nothing (no __init__)."""
    pkg = tmp_path / "navig_partial" / "navig_partial"
    pkg.mkdir(parents=True)  # exists — but find_spec will answer None
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [("navig_partial", str(pkg), "navig_partial")])
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    (finding,) = doc._editable_findings()
    assert finding[0] == "navig_partial"
    assert "no module resolves" in finding[1]
    assert "partial" in finding[1]


def test_a_raising_find_spec_is_a_finding_not_a_crash(tmp_path, monkeypatch):
    pkg = tmp_path / "navig_boom"
    pkg.mkdir()
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [("navig_boom", str(pkg), "navig_boom")])

    def boom(name):
        raise AttributeError("broken finder")

    monkeypatch.setattr(importlib.util, "find_spec", boom)
    (finding,) = doc._editable_findings()
    assert finding[0] == "navig_boom"
    assert "AttributeError" in finding[1]


def test_a_healthy_mapping_reports_one_ok_row(tmp_path, monkeypatch):
    pkg = tmp_path / "navig_ok"
    pkg.mkdir()
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [("navig_ok", str(pkg), "navig_ok")])
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    (row,) = doc.check_editable_installs()
    assert row[1] is True
    assert "all resolve" in row.detail


def test_foreign_editables_get_existence_checks_only(tmp_path, monkeypatch):
    """A third-party editable must never be probed through the import system."""
    pkg = tmp_path / "third" / "mod"
    pkg.mkdir(parents=True)
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [("third_party_mod", str(pkg), "third_party_mod")])

    def must_not_run(name):
        raise AssertionError(f"find_spec must not be asked about foreign modules: {name}")

    monkeypatch.setattr(importlib.util, "find_spec", must_not_run)
    assert doc._editable_findings() == []


def test_zero_editables_is_a_healthy_row_not_a_failure(monkeypatch):
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [])
    (row,) = doc.check_editable_installs()
    assert row[1] is True
    assert "regular install" in row.detail


def test_a_mapping_path_with_braces_is_parsed_not_dropped(tmp_path, monkeypatch):
    """A brace-counting scan read the `}` inside a path as the end of the literal (an
    unbalanced `old}` closes the dict early), failed to parse, and dropped the finder —
    hiding a dead target."""
    target = str(tmp_path / "old}" / "{archived}" / "navig_braced")
    _write_finder(tmp_path, "navig_braced", target)
    monkeypatch.setattr(doc.sys, "path", [str(tmp_path), *doc.sys.path])
    maps = doc._editable_mappings()
    assert ("navig_braced", target, "navig_braced") in maps, maps


def test_an_orphan_finder_with_no_pth_is_not_reported(tmp_path, monkeypatch):
    """A finder left behind by an uninstall maps nothing — no .pth imports it — so a
    dead target in it must not fail doctor."""
    _write_finder(tmp_path, "navig_orphan", str(tmp_path / "gone" / "navig_orphan"), pth=False)
    monkeypatch.setattr(doc.sys, "path", [str(tmp_path)])
    assert doc._editable_mappings() == []
    assert doc._editable_findings() == []


def test_a_single_file_module_target_is_present(tmp_path, monkeypatch):
    """setuptools maps a top-level py_module to `/checkout/foo` and imports `foo.py` —
    the extensionless path never exists, and was reported as "target gone"."""
    (tmp_path / "foo.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(doc, "_editable_mappings", lambda: [("foo", str(tmp_path / "foo"), "foo")])
    assert doc._editable_findings() == []


def test_the_uninstall_hint_names_the_distribution_not_the_module(tmp_path, monkeypatch):
    """`bs4` is the import name; `pip uninstall bs4` leaves beautifulsoup4 installed."""
    stem = "__editable___beautifulsoup4_4_12_0_finder"
    (tmp_path / (stem + ".py")).write_text(
        FINDER_TMPL % ("bs4", str(tmp_path / "gone" / "bs4")), encoding="utf-8"
    )
    (tmp_path / "__editable__.beautifulsoup4-4.12.0.pth").write_text(
        f"import {stem}; {stem}.install()" + chr(10), encoding="utf-8"
    )
    monkeypatch.setattr(doc.sys, "path", [str(tmp_path)])
    (finding,) = doc._editable_findings()
    assert finding[0] == "bs4"
    assert "pip uninstall beautifulsoup4" in finding[1], finding[1]
