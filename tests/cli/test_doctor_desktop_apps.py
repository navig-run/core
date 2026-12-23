"""`navig doctor` → Desktop Apps: which Anchor is installed, and whether login starts THAT one.

The outage this pins
--------------------
Anchor ran at every login for weeks as a development binary
(``target/debug/navig-anchor.exe``), whose frontend is a dev server that is never up at
boot -- so every window was a browser error page -- and nothing on the machine could say
so. Version alone cannot tell two builds apart (every rebuild is "0.2.0").

The judgement on the `Run` entry is a pure function, so its three failure shapes can be
pinned here without a registry. The rows that DO read the machine are exercised for the
one property every doctor row must have: never green over an unknown.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from navig.commands import doctor

INSTALLED = Path(r"C:\Users\me\AppData\Local\NAVIG Anchor\navig-anchor.exe")


def test_a_dev_binary_in_the_run_key_is_the_original_outage_and_says_so() -> None:
    row = doctor._judge_anchor_login(r"E:\repo\target\debug\navig-anchor.exe ", INSTALLED)
    assert row[0] == doctor._WARN and row[1] is False
    assert "NOT the installed one" in row.detail
    assert "development build" in row.detail
    assert "can't reach this page" in row.detail  # the symptom the user actually saw


def test_some_other_binary_is_flagged_without_the_dev_hint() -> None:
    row = doctor._judge_anchor_login(r'"D:\old\NAVIG Anchor\navig-anchor.exe"', INSTALLED)
    assert row[1] is False and "NOT the installed one" in row.detail
    assert "development build" not in row.detail


def test_the_right_binary_unquoted_is_a_warn_with_the_reason() -> None:
    row = doctor._judge_anchor_login(str(INSTALLED), INSTALLED)
    assert row[0] == doctor._WARN
    assert "unquoted" in row.detail and "Program.exe" in row.detail


def test_the_right_binary_quoted_is_green() -> None:
    row = doctor._judge_anchor_login(f'"{INSTALLED}"', INSTALLED)
    assert row[0] == doctor._OK and row[1] is True
    assert "quoted" in row.detail


def test_a_longer_path_that_merely_starts_with_the_installed_one_is_not_a_match() -> None:
    row = doctor._judge_anchor_login(f'"{INSTALLED}.bak"', INSTALLED)
    assert row[1] is False and "NOT the installed one" in row.detail


def test_case_is_ignored_because_windows_paths_are() -> None:
    row = doctor._judge_anchor_login(f'"{str(INSTALLED).upper()}"', INSTALLED)
    assert row[1] is True


def test_running_from_the_installed_binary_is_green(tmp_path: Path) -> None:
    exe = tmp_path / "navig-anchor.exe"
    exe.write_bytes(b"MZ")
    row = doctor._judge_anchor_running([str(exe)], exe)
    assert row[0] == doctor._OK and row[1] is True
    assert "installed binary: 1" in row.detail


def test_a_dev_copy_running_alongside_the_installed_one_is_named_not_hidden(tmp_path: Path) -> None:
    exe = tmp_path / "navig-anchor.exe"
    exe.write_bytes(b"MZ")
    dev = r"E:\repo\target\debug\navig-anchor.exe"
    row = doctor._judge_anchor_running([str(exe), dev], exe)
    # A warn, not a tick: a green row collapses to "Desktop Apps: all OK" and hides it.
    assert row[0] == doctor._WARN and row[1] is False
    assert "ALSO running" in row.detail and dev in row.detail


def test_an_unreadable_copy_alongside_the_installed_one_is_a_warn(tmp_path: Path) -> None:
    """An elevated second Anchor (exe=None) next to the installed one is still an unknown."""
    exe = tmp_path / "navig-anchor.exe"
    exe.write_bytes(b"MZ")
    row = doctor._judge_anchor_running([str(exe), None], exe)
    assert row[0] == doctor._WARN and row[1] is False
    assert "installed binary: 1" in row.detail and "could not be read" in row.detail


def test_only_a_different_binary_running_is_a_warn_naming_it(tmp_path: Path) -> None:
    exe = tmp_path / "navig-anchor.exe"
    dev = r"E:\repo\target\debug\navig-anchor.exe"
    row = doctor._judge_anchor_running([dev], exe)
    assert row[0] == doctor._WARN and "DIFFERENT" in row.detail and dev in row.detail


def test_an_unreadable_process_path_is_not_checked_never_an_accusation(tmp_path: Path) -> None:
    """psutil returns exe=None for an elevated Anchor: that is an unknown, not 'a different one'."""
    exe = tmp_path / "navig-anchor.exe"
    row = doctor._judge_anchor_running([None], exe)
    assert row[0] == doctor._WARN and row[1] is False
    assert "not checked" in row.detail and "could not be read" in row.detail
    assert "DIFFERENT" not in row.detail


def test_nothing_running_is_green_with_the_launch_hint(tmp_path: Path) -> None:
    row = doctor._judge_anchor_running([], tmp_path / "navig-anchor.exe")
    assert row[1] is True and "launch it" in row.detail


@pytest.mark.skipif(doctor.sys.platform != "win32", reason="the rows are Windows-only by design")
def test_the_section_never_reports_green_over_an_unknown(monkeypatch, tmp_path: Path) -> None:
    """The one contract every doctor row must keep: could-not-verify is a warn, not a tick.

    The scenario is FORCED, not found: a known installed Anchor under a private
    LOCALAPPDATA (so every machine-reading row is emitted), and psutil taken away (the
    one dependency the "running" row cannot verify without). Then the exact row is
    asserted -- a loop with a filter would pass on a machine with no Anchor at all.
    """
    fake = tmp_path / "NAVIG Anchor" / "navig-anchor.exe"
    fake.parent.mkdir()
    fake.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    import builtins

    real_import = builtins.__import__

    def no_psutil(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("simulated")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_psutil)
    rows = doctor.check_desktop_apps()
    by_label = {row.label: row for row in rows}

    installed = by_label["Anchor installed"]
    assert installed[1] is True and str(fake) in installed.detail and "built" in installed.detail

    running = by_label["Anchor running"]
    assert running[0] == doctor._WARN and running[1] is False, running[2]
    assert "not checked" in running.detail and "psutil" in running.detail


@pytest.mark.skipif(doctor.sys.platform != "win32", reason="the rows are Windows-only by design")
def test_no_anchor_on_the_machine_is_one_green_row_not_silence(monkeypatch, tmp_path: Path) -> None:
    """Not installed is a fact worth one line (it is optional), never a missing section."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    # The Store query is part of "not installed" now; pin its no-hit answer rather
    # than spawning PowerShell from a unit test.
    monkeypatch.setattr(doctor, "discover_packaged_anchor", lambda: (None, None))
    rows = doctor.check_desktop_apps()
    assert len(rows) == 1
    assert rows[0][1] is True and "not installed" in rows[0].detail


# ── the Store (MSIX) install: a second layout, not "not installed" ─────────────
#
# Neither candidate path holds a package-managed exe (it lives under WindowsApps),
# so the section used to return the green `not installed` row and skip the two
# checks behind it — a Store install reported as an absent one, with every light
# green. Each test injects a discovery result; the real PowerShell query is pinned
# separately, below, and needs a machine with the Store build to exercise end to end.


def _store_package(tmp_path: Path) -> dict:
    return {
        "family": "dev.navig.anchor_1.2.0.0_x64__abcd1234",
        "version": "1.2.0.0",
        "exe": str(
            tmp_path
            / "WindowsApps"
            / "dev.navig.anchor_1.2.0.0_x64__abcd1234"
            / "NAVIG Anchor.exe"
        ),
    }


@pytest.mark.skipif(doctor.sys.platform != "win32", reason="the rows are Windows-only by design")
def test_a_store_package_is_reported_installed_and_its_login_row_is_honest(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    package = _store_package(tmp_path)
    monkeypatch.setattr(
        doctor, "discover_packaged_anchor", lambda: (dict(package), None)
    )

    rows = doctor.check_desktop_apps()
    by_label = {row.label: row for row in rows}

    assert "Anchor" not in by_label, "the green 'not installed' row must be gone"
    installed = by_label["Anchor installed"]
    assert installed[1] is True
    assert "Store/MSIX" in installed.detail and package["family"] in installed.detail

    # The two checks that used to be skipped outright both have to be emitted.
    assert "Anchor running" in by_label, "the running row was skipped for a Store install"
    login = by_label["Anchor at login"]
    assert login[0] == doctor._WARN and login[1] is False, login[2]
    assert "StartupTask" in login.detail and "NAVIGAnchorStartup" in login.detail
    assert "Settings" in login.detail, "the row must say where the state actually lives"
    # Never the unpackaged judgement: a Run key this install never writes.
    assert "quoted" not in login.detail
    assert "NOT the installed one" not in login.detail
    assert "not checked" in login.detail


@pytest.mark.skipif(doctor.sys.platform != "win32", reason="the rows are Windows-only by design")
def test_a_store_query_that_cannot_run_is_a_warn_never_a_green_not_installed(
    monkeypatch, tmp_path: Path
) -> None:
    """Could-not-verify is the honest state; `not installed` is a claim."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))
    monkeypatch.setattr(
        doctor, "discover_packaged_anchor", lambda: (None, "PowerShell is unavailable")
    )

    rows = doctor.check_desktop_apps()
    assert len(rows) == 1, rows
    row = rows[0]
    assert row.label == "Anchor installed"
    assert row[0] == doctor._WARN and row[1] is False
    assert "not checked" in row.detail and "not installed" not in row.detail


def test_no_powershell_means_an_error_not_an_empty_answer(monkeypatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda *_a, **_k: None)
    out, err = doctor._run_powershell("Get-AppxPackage")
    assert out is None and err and "PowerShell is unavailable" in err
    # …and discovery turns that into the warn the caller reports.
    package, err = doctor.discover_packaged_anchor()
    assert package is None and err and "unavailable" in err


def test_discovery_parses_a_hit_and_reads_an_empty_answer_as_no_package(monkeypatch) -> None:
    hit = (
        '[{"family":"dev.navig.anchor_1.2.0.0_x64__z","version":"1.2.0.0",'
        '"exe":"C:/Program Files/WindowsApps/dev.navig.anchor_1.2.0.0_x64__z/NAVIG Anchor.exe"}]'
    )
    monkeypatch.setattr(doctor, "_run_powershell", lambda *a, **k: (hit, None))
    package, err = doctor.discover_packaged_anchor()
    assert err is None and package is not None
    assert package["family"].startswith("dev.navig.anchor")
    assert package["exe"].endswith("NAVIG Anchor.exe")

    for empty in ("", "   ", "null", "[]"):
        monkeypatch.setattr(doctor, "_run_powershell", lambda *a, _e=empty, **k: (_e, None))
        assert doctor.discover_packaged_anchor() == (None, None), empty

    monkeypatch.setattr(doctor, "_run_powershell", lambda *a, **k: ("{not json", None))
    package, err = doctor.discover_packaged_anchor()
    assert package is None and err and "could not be read" in err


def test_the_packaged_executable_spelling_is_recognised_as_a_live_anchor() -> None:
    """AppxManifest declares `Executable="NAVIG Anchor.exe"` — a DIFFERENT name from
    the NSIS `navig-anchor.exe`. A filter keyed on only one of them makes the running
    row report "no", green, while the packaged app is running."""
    assert "NAVIG Anchor.exe".lower() in doctor._ANCHOR_PROCESS_NAMES
    assert "navig-anchor.exe" in doctor._ANCHOR_PROCESS_NAMES


def test_the_identity_words_are_only_a_prefilter_so_the_display_name_decides(
    monkeypatch,
) -> None:
    """The Partner Center identity name is NOT in the repository (the manifest
    template still carries `{{STORE_PACKAGE_IDENTITY_NAME}}`), so discovery pre-filters
    on `navig|anchor` — which also matches an unrelated app. The prefilter is
    deliberately loose; identity is what the PowerShell side reads out of the
    package's own DisplayName, and what reaches here for a non-NAVIG package is the
    empty answer below: verified-absent, never a guess."""
    assert doctor._PACKAGED_ANCHOR_NAME_RE.search("AnchorVPN") is not None
    monkeypatch.setattr(doctor, "_run_powershell", lambda *a, **k: ("", None))
    assert doctor.discover_packaged_anchor() == (None, None)


@pytest.mark.skipif(doctor.sys.platform == "win32", reason="elsewhere the section must be silent")
def test_the_section_is_silent_off_windows() -> None:
    assert doctor.check_desktop_apps() == []


@pytest.mark.skipif(doctor.sys.platform != "win32", reason="the rows are Windows-only by design")
def test_the_bundled_product_binary_name_is_found(monkeypatch, tmp_path: Path) -> None:
    """A real NSIS install ships `NAVIG Anchor.exe` (the productName), not the cargo
    name — looking only for `navig-anchor.exe` reported an installed Anchor as absent."""
    bundled = tmp_path / "la" / "NAVIG Anchor" / "NAVIG Anchor.exe"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "pf"))

    rows = doctor.check_desktop_apps()
    by_label = {row.label: row for row in rows}

    assert "Anchor installed" in by_label, rows
    assert str(bundled) in by_label["Anchor installed"].detail
