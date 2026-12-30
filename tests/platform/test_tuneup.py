"""The PC upkeep engine: what counts as junk, what winget said, what start-up means."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from navig.platform import tuneup

WINGET = (
    "   - \r   \\ \r"
    "Name                                 Id                      Version      Available    Source\r\n"
    "--------------------------------------------------------------------------------------------\r\n"
    "Git                                  Git.Git                 2.53.0.2     2.56.1.2     winget\r\n"
    ".NET Framework 4.8.1 Targeting Pack  Microsoft.WindowsSDK    < 10.0.28000 10.0.28000.3 winget\r\n"
    "OpenAL                               CreativeTechnology.AL   Unknown      1.1          winget\r\n"
    "3 upgrades available.\r\n"
)


def _age(path: Path, days: float) -> None:
    then = time.time() - days * 86_400
    os.utime(path, (then, then))


def test_winget_rows_are_read_and_guesses_are_marked():
    rows = tuneup.parse_winget_upgrades(WINGET)
    assert [(r.id, r.version, r.available, r.certain) for r in rows] == [
        ("Git.Git", "2.53.0.2", "2.56.1.2", True),
        ("Microsoft.WindowsSDK", "< 10.0.28000", "10.0.28000.3", False),
        ("CreativeTechnology.AL", "Unknown", "1.1", False),
    ]
    assert rows[1].name == ".NET Framework 4.8.1 Targeting Pack"


def test_a_translated_header_reads_the_same():
    header = "Name                                 Id                      Version      Available    Source"
    other = "Имя                                  ИД                      Версия       Доступно     Источник"
    assert len(tuneup.parse_winget_upgrades(WINGET.replace(header, other))) == 3


def test_a_winget_failure_is_not_reported_as_up_to_date(monkeypatch):
    monkeypatch.setattr(tuneup.capabilities, "is_windows", lambda: True)
    with pytest.raises(tuneup.TuneupError, match="source is broken"):
        tuneup.list_upgrades(run=lambda _a, _t: (0x8A15000F, "The source is broken\n"))
    assert tuneup.list_upgrades(run=lambda _a, _t: (0x8A15002B, "No updates\n")) == []


@pytest.mark.parametrize(
    ("code", "state", "ok"),
    [(0, "updated", True), (0x8A15007D - 2**32, "needs-user", False), (0x8A150006, "failed", False)],
)
def test_upgrade_codes_become_a_state(code, state, ok):
    result = tuneup.upgrade("X.Y", run=lambda _a, _t: (code, "Installer failed\n"))
    assert (result.state, result.ok) == (state, ok)


def test_an_installer_that_hangs_is_one_failed_result():
    def hang(_args, _timeout):
        raise tuneup.TuneupError("winget did not finish within 1 s")

    assert tuneup.upgrade("X.Y", run=hang).state == "failed"


def test_cleaning_removes_old_files_and_keeps_fresh_ones(tmp_path):
    (tmp_path / "sub").mkdir()
    old, fresh = tmp_path / "sub" / "old.tmp", tmp_path / "fresh.tmp"
    old.write_bytes(b"x" * 10)
    fresh.write_bytes(b"y" * 5)
    _age(old, 5)
    target = tuneup.JunkTarget("t", tmp_path, 2)
    assert (tuneup.measure_junk(target).files, tuneup.measure_junk(target).bytes) == (1, 10)
    assert tuneup.clean_junk(target).bytes == 10
    assert not old.exists()
    assert fresh.exists()


def test_cleaning_never_follows_a_link_out_of_the_folder(tmp_path):
    outside, junk = tmp_path / "documents", tmp_path / "junk"
    outside.mkdir()
    junk.mkdir()
    precious = outside / "precious.txt"
    precious.write_text("keep me")
    _age(precious, 100)
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junk / "link"), str(outside)], check=True, capture_output=True)
    else:
        (junk / "link").symlink_to(outside, target_is_directory=True)
    assert (junk / "link" / "precious.txt").exists()  # the link really leads there
    assert tuneup.clean_junk(tuneup.JunkTarget("t", junk, 0)).files == 0
    assert precious.exists()


def test_a_spent_budget_says_the_count_is_partial(tmp_path):
    for i in range(3):
        (tmp_path / f"{i}").write_bytes(b"x")
    target = tuneup.JunkTarget("t", tmp_path, 0)
    assert not tuneup.measure_junk(target, budget=-1).complete
    assert tuneup.measure_junk(target).complete


def test_personal_folders_are_never_junk():
    personal = {Path.home() / n for n in ("Downloads", "Desktop", "Documents")} | {Path.home()}
    targets = tuneup.junk_targets()
    assert targets, "the temp folder always exists"
    for target in targets:
        assert target.path not in personal
        assert not any(p.is_relative_to(target.path) for p in personal)


def test_startup_names_match_exactly_first_then_uniquely():
    entries = [tuneup.StartupEntry(n, "", "user", True) for n in ("Steam", "SteamVR", "NordVPN")]
    assert tuneup.find_startup("steam", entries).name == "Steam"
    assert tuneup.find_startup("nord", entries).name == "NordVPN"
    with pytest.raises(tuneup.TuneupError, match="matches several"):
        tuneup.find_startup("tea", entries)
    with pytest.raises(tuneup.TuneupError, match="no start-up entry"):
        tuneup.find_startup("zoom", entries)


@pytest.mark.parametrize("scope", ["user", "machine32"])
@pytest.mark.skipif(sys.platform != "win32", reason="start-up entries live in the Windows registry")
def test_switching_a_startup_entry_off_and_on_round_trips(monkeypatch, scope):
    import winreg

    scratch = r"Software\NAVIG-test-tuneup"
    names = ("RUN_KEY", "APPROVED_KEY", "RUN_KEY_32", "APPROVED_KEY_32")
    for name in names:
        monkeypatch.setattr(tuneup, name, f"{scratch}\\{name}")
    run_key = tuneup._run_key(scope)
    monkeypatch.setattr(tuneup, "_hive", lambda _scope: winreg.HKEY_CURRENT_USER)
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, run_key) as key:
            winreg.SetValueEx(key, "Game", 0, winreg.REG_SZ, "game.exe")

        def state() -> bool:
            return next(e for e in tuneup.list_startup() if e.scope == scope).enabled

        assert state() is True
        entry = next(e for e in tuneup.list_startup() if e.scope == scope)
        tuneup.set_startup(entry, False)
        assert state() is False
        tuneup.set_startup(entry, True)
        assert state() is True
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_key) as key:
            assert winreg.QueryValueEx(key, "Game")[0] == "game.exe"
    finally:
        for sub in (*(f"\\{n}" for n in names), ""):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, scratch + sub)
            except FileNotFoundError:
                pass


def test_tasklist_memory_is_read_in_any_locale():
    text = '"a.exe","1","Services","0","3\xa0712 K"\n"b.exe","2","Console","1","1.024 K"\n'
    assert tuneup.parse_tasklist(text) == [("a.exe", 3712 * 1024), ("b.exe", 1024 * 1024)]
