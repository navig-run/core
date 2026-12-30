"""Reclaiming profile disk — and refusing everything that isn't clearly disposable.

`~/.navig/cdp-profiles` reached **13 GB** on the machine this was written for. A browser
profile is a full Chrome user-data dir (caches, service workers, IndexedDB), so it grows
without bound and silently.

Deleting one destroys logins, so the tests that matter are the REFUSALS — above all the
`real` profile, whose `user_data_dir` points at the operator's ACTUAL Chrome data
directory. Deleting that would take their real browser's history, cookies and saved
passwords with it.
"""

from __future__ import annotations

import pytest

from navig.browser import cdp_actions as A


def _mkprofile(tmp_path, name: str, size: int = 2048):
    d = tmp_path / "cdp-profiles" / "named" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "blob.bin").write_bytes(b"x" * size)
    return d


@pytest.fixture
def usage(monkeypatch):
    """Drive profile_prune from a synthetic usage report."""
    state: dict = {"named": [], "orphans": [], "sessions": [], "root": "/tmp/cdp-profiles",
                   "total_bytes": 0, "ok": True}
    monkeypatch.setattr(A, "profile_usage", lambda: state)
    monkeypatch.setattr(A, "_launched_entries", lambda: [])
    return state


def _named(name, path, *, real=False, running=False, size=1024):
    return {"name": name, "user_data_dir": path, "bytes": size, "last_used": 0,
            "real": real, "running": running}


# ── refusals ──────────────────────────────────────────────────────────────────


def test_refuses_a_real_chrome_profile(usage, tmp_path):
    """The one that would destroy the operator's actual browser. No override exists."""
    d = _mkprofile(tmp_path, "myrealchrome")
    usage["named"] = [_named("myrealchrome", str(d), real=True)]
    res = A.profile_prune(["myrealchrome"], sessions=False, dry_run=True)
    assert res["planned"] == []
    assert "REAL Chrome data" in res["refused"][0]["why"]
    assert d.exists()


def test_a_real_profile_is_refused_even_when_not_dry_run(usage, tmp_path):
    """The refusal must live in the planner, not in the confirmation prompt."""
    d = _mkprofile(tmp_path, "myrealchrome")
    usage["named"] = [_named("myrealchrome", str(d), real=True)]
    res = A.profile_prune(["myrealchrome"], sessions=False, dry_run=False)
    assert res["deleted"] == []
    assert d.exists(), "a real Chrome profile must survive a non-dry-run prune"


def test_refuses_a_running_profile(usage, tmp_path):
    d = _mkprofile(tmp_path, "busy")
    usage["named"] = [_named("busy", str(d), running=True)]
    res = A.profile_prune(["busy"], sessions=False, dry_run=False)
    assert res["deleted"] == []
    assert "currently running" in res["refused"][0]["why"]
    assert d.exists()


def test_never_selects_a_named_profile_that_was_not_asked_for(usage, tmp_path):
    """'Looks unused' is not consent — a profile holds logins."""
    d = _mkprofile(tmp_path, "research")
    usage["named"] = [_named("research", str(d))]
    res = A.profile_prune([], sessions=False, dry_run=True)
    assert res["planned"] == []
    assert d.exists()


def test_refuses_a_session_dir_a_launched_browser_is_using(usage, monkeypatch, tmp_path):
    """37 sessions can be live at once; deleting under one corrupts what is left."""
    live = tmp_path / "cdp-profiles" / "sessions" / "s1"
    live.mkdir(parents=True)
    usage["sessions"] = [{"path": str(live), "bytes": 10, "mtime": 0}]
    monkeypatch.setattr(A, "_launched_entries", lambda: [{"user_data_dir": str(live)}])
    res = A.profile_prune([], sessions=True, dry_run=False)
    assert res["deleted"] == []
    assert "a launched browser is using it" in res["refused"][0]["why"]
    assert live.exists()


def test_unknown_name_is_reported_not_silently_ignored(usage):
    res = A.profile_prune(["ghost"], sessions=False, dry_run=True)
    assert res["planned"] == []
    assert res["refused"][0]["name"] == "ghost"


# ── the things it does do ─────────────────────────────────────────────────────


def test_dry_run_deletes_nothing(usage, tmp_path):
    d = _mkprofile(tmp_path, "spare")
    usage["named"] = [_named("spare", str(d))]
    res = A.profile_prune(["spare"], sessions=False, dry_run=True)
    assert res["planned"][0]["name"] == "spare"
    assert res["deleted"] == [] and res["freed_bytes"] == 0
    assert d.exists(), "a dry run must not touch the disk"


def test_deletes_a_named_profile_when_explicitly_asked(usage, monkeypatch, tmp_path):
    d = _mkprofile(tmp_path, "spare", size=4096)
    usage["named"] = [_named("spare", str(d), size=4096)]
    removed: list[str] = []
    monkeypatch.setattr("navig.browser.profiles.remove_profile",
                        lambda n: removed.append(n) or True)
    res = A.profile_prune(["spare"], sessions=False, dry_run=False)
    assert not d.exists()
    assert res["freed_bytes"] == 4096
    assert removed == ["spare"], "the registry entry must go with the bytes"


def test_sweeps_a_free_session_dir(usage, tmp_path):
    s = tmp_path / "cdp-profiles" / "sessions" / "s2"
    s.mkdir(parents=True)
    (s / "f").write_bytes(b"y" * 512)
    usage["sessions"] = [{"path": str(s), "bytes": 512, "mtime": 0}]
    res = A.profile_prune([], sessions=True, dry_run=False)
    assert not s.exists()
    assert res["freed_bytes"] == 512


def test_an_orphan_dir_can_be_pruned_by_name(usage, tmp_path):
    """A dir under named/ with no registry entry — invisible before, and 1.6 GB of it."""
    d = _mkprofile(tmp_path, "leftover", size=2048)
    usage["orphans"] = [{"name": "leftover", "path": str(d), "bytes": 2048, "mtime": 0}]
    res = A.profile_prune(["leftover"], sessions=False, dry_run=False)
    assert not d.exists()
    assert res["freed_bytes"] == 2048
    assert not res["refused"], "an orphan that exists must not also be reported missing"


def test_a_failed_delete_is_reported_not_swallowed(usage, monkeypatch, tmp_path):
    d = _mkprofile(tmp_path, "locked")
    usage["named"] = [_named("locked", str(d))]

    def _boom(path):
        raise OSError("file in use by another process")

    monkeypatch.setattr("shutil.rmtree", _boom)
    res = A.profile_prune(["locked"], sessions=False, dry_run=False)
    assert res["ok"] is False
    assert "file in use" in res["errors"][0]
    assert res["freed_bytes"] == 0


def test_the_orphan_prune_hint_quotes_a_name_with_spaces(usage, monkeypatch, tmp_path):
    """`profile prune old client` is two names to Typer; the printed hint must be runnable."""
    import shlex
    import sys

    from navig_browser.commands import cdp as cdp_cmd

    d = _mkprofile(tmp_path, "old client")
    usage["orphans"] = [{"name": "old client", "path": str(d), "bytes": 2048, "mtime": 0}]
    lines: list[str] = []
    monkeypatch.setattr(cdp_cmd.ch, "dim", lambda msg, *a, **k: lines.append(str(msg)))
    monkeypatch.setattr(cdp_cmd.ch.console, "print", lambda *a, **k: None)

    cdp_cmd.profile_usage_cmd(json_out=False)

    hint = next(line for line in lines if "an orphaned dir" in line)
    expected = '"old client"' if sys.platform == "win32" else shlex.quote("old client")
    assert f"profile prune {expected}" in hint, hint


@pytest.mark.parametrize("name", ["leftover", "a.b-c_1"])
def test_a_plain_orphan_name_is_printed_bare(name):
    from navig_browser.commands import cdp as cdp_cmd

    assert cdp_cmd._shell_arg(name) == name


def test_a_powershell_expanding_name_gets_single_quotes_on_windows(monkeypatch):
    from navig_browser.commands import cdp as cdp_cmd

    monkeypatch.setattr("sys.platform", "win32")
    assert cdp_cmd._shell_arg("a $b") == "'a $b'"
    assert cdp_cmd._shell_arg("it's $x") == "'it''s $x'"


# ── an orphan can hold the only copy of a login ───────────────────────────────


def _login_db(path, passwords: int):
    import sqlite3
    from contextlib import closing

    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE logins (origin_url TEXT, blacklisted_by_user INTEGER)")
        con.executemany("INSERT INTO logins VALUES (?, ?)",
                        [(f"https://s{i}.test", 0) for i in range(passwords)] + [("https://never.test", 1)])
        con.commit()


def _cookie_db(path, hosts):
    import sqlite3
    from contextlib import closing

    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE cookies (host_key TEXT)")
        con.executemany("INSERT INTO cookies VALUES (?)", [(h,) for h in hosts])
        con.commit()


def test_saved_state_counts_passwords_and_cookie_sites(tmp_path):
    _login_db(tmp_path / "Default" / "Login Data", 2)
    _cookie_db(tmp_path / "Default" / "Network" / "Cookies", ["a.test", "a.test", "b.test"])
    before = sorted(p.name for p in tmp_path.rglob("*"))
    assert A.saved_state(str(tmp_path)) == {"passwords": 2, "cookie_sites": 2, "holds_logins": True}
    assert sorted(p.name for p in tmp_path.rglob("*")) == before, "reading must leave no journal"


def test_a_profile_with_nothing_saved_holds_no_logins(tmp_path):
    _login_db(tmp_path / "Default" / "Login Data", 0)
    _cookie_db(tmp_path / "Default" / "Network" / "Cookies", [])
    assert A.saved_state(str(tmp_path))["holds_logins"] is False


def test_an_unreadable_login_file_counts_as_holding_logins(tmp_path):
    (tmp_path / "Default").mkdir()
    (tmp_path / "Default" / "Login Data").write_bytes(b"not a database at all" * 50)
    state = A.saved_state(str(tmp_path))
    assert state["passwords"] is None and state["holds_logins"] is True


def test_refuses_an_orphan_a_browser_is_open_on(usage, tmp_path):
    """No registry entry means no port to probe, so this one used to be deleted while open."""
    d = _mkprofile(tmp_path, "live")
    usage["orphans"] = [{"name": "live", "path": str(d), "bytes": 1, "mtime": 0, "running": True}]
    res = A.profile_prune(["live"], sessions=False, dry_run=False)
    assert d.exists() and res["planned"] == []
    assert [r["name"] for r in res["refused"]] == ["live"]
    assert "open on it" in res["refused"][0]["why"]


def test_an_idle_dir_is_not_in_use(tmp_path):
    assert A.profile_dir_in_use(str(tmp_path)) is False


@pytest.mark.skipif("sys.platform != 'win32'", reason="Chrome's lockfile is Windows-only")
def test_a_held_lockfile_means_in_use(tmp_path):
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = wintypes.HANDLE
    k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                              wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    lock = tmp_path / "lockfile"
    # GENERIC_WRITE, share nothing, CREATE_ALWAYS: how Chrome holds it.
    handle = k.CreateFileW(str(lock), 0x40000000, 0, None, 2, 0, None)
    try:
        assert A.profile_dir_in_use(str(tmp_path)) is True
    finally:
        k.CloseHandle(handle)
    assert A.profile_dir_in_use(str(tmp_path)) is False, "a leftover file is not a live browser"


@pytest.mark.skipif("sys.platform == 'win32'", reason="SingletonLock is a POSIX symlink")
def test_a_singleton_lock_counts_only_while_its_pid_lives(tmp_path):
    import os

    lock = tmp_path / "SingletonLock"
    lock.symlink_to(f"host-{os.getpid()}")
    assert A.profile_dir_in_use(str(tmp_path)) is True
    lock.unlink()
    lock.symlink_to("host-999999999")
    assert A.profile_dir_in_use(str(tmp_path)) is False


def test_the_usage_hint_offers_to_keep_an_orphan_with_logins(usage, monkeypatch, tmp_path):
    from navig_browser.commands import cdp as cdp_cmd

    usage["orphans"] = [{"name": "play", "path": str(tmp_path), "bytes": 9, "mtime": 0,
                         "passwords": 0, "cookie_sites": 3, "holds_logins": True}]
    lines: list[str] = []
    monkeypatch.setattr(cdp_cmd.ch, "dim", lambda msg, *a, **k: lines.append(str(msg)))
    monkeypatch.setattr(cdp_cmd.ch.console, "print", lambda *a, **k: None)
    cdp_cmd.profile_usage_cmd(json_out=False)
    hint = next(line for line in lines if "profile new play" in line)
    assert "keep" in hint and "logins too" in hint
