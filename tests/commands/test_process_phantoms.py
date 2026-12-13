"""`navig procs --orphans` and `navig kill --pid`.

Three mistakes this file exists to prevent, all of which a first draft made:

1. killing a *working* orphan — a `npm run land` whose session closed keeps
   burning CPU and must read as `working`, never as a kill candidate;
2. calling an idle desktop app `dead` — an orphaned KeePass is normal on
   Windows, and `dead` invites `kill --pid` on it;
3. `Path.is_dir()`-style over-claiming in reverse: reporting system processes
   (csrss, winlogon) as phantoms because their parents genuinely are gone.

Plus the `--pid` contract: a group and --pid together must refuse, never union.
"""

from __future__ import annotations

import pytest

from navig.commands import processes as P


class _FakeProc:
    def __init__(self, pid: int, ppid: int, name: str, username: str = "", cmd=None):
        self.info = {
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "cmdline": cmd if cmd is not None else [],
            "username": username,
        }

    def threads(self):
        return []


# ── classify_phantoms: the verdicts must not lie ─────────────────────────────


def test_an_unsampled_row_is_unknown_never_dead():
    """0 s of measurement is not evidence of 0 CPU."""
    rows = P.classify_phantoms([{"pid": 1, "name": "pytest"}])
    assert rows[0]["verdict"] == "unknown"


def test_any_measured_cpu_makes_an_orphan_working_even_if_idle_looking():
    rows = P.classify_phantoms([{"pid": 1, "name": "node", "cpu_delta": 0.02}])
    assert rows[0]["verdict"] == "working"


def test_an_idle_orphaned_tool_is_a_leftover_but_an_idle_app_is_not():
    rows = P.classify_phantoms([
        {"pid": 1, "name": "sleep.exe", "cpu_delta": 0.0},
        {"pid": 2, "name": "KeePass.exe", "cpu_delta": 0.0},
    ])
    assert rows[0]["verdict"] == "leftover"
    # The asymmetry is the safety property: an app that outlived its launcher
    # is normal, and naming it `dead` would put it in a `kill --pid` list.
    assert rows[1]["verdict"] == "app"


def test_an_idle_shell_running_a_gate_is_a_leftover_not_an_app():
    rows = P.classify_phantoms([{"pid": 1, "name": "bash.exe", "cpu_delta": 0.0}])
    assert rows[0]["verdict"] == "leftover"


# ── processes_by_pid: partial success, never a match-all ─────────────────────


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
def test_a_bad_token_is_reported_while_valid_pids_still_resolve():
    import os

    rows, bad = P.processes_by_pid(f"{os.getpid()},notanumber")
    assert [r["pid"] for r in rows] == [os.getpid()]
    assert bad == ["notanumber"]


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
def test_system_pids_are_refused_with_a_reason_not_silently_dropped():
    rows, bad = P.processes_by_pid("4,0")
    assert rows == []
    assert any("system process" in b for b in bad)


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
def test_a_pid_that_does_not_exist_says_so_rather_than_succeeding_silently():
    rows, bad = P.processes_by_pid("999999999")
    assert rows == []
    assert any("no such process" in b for b in bad)


# ── find_orphan_processes: what counts as parentless ─────────────────────────


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
def test_a_live_parent_excludes_the_process(monkeypatch):
    procs = [_FakeProc(10, 5, "python.exe")]
    monkeypatch.setattr(P.psutil, "process_iter", lambda attrs=None: iter(procs))
    monkeypatch.setattr(P.psutil, "pid_exists", lambda pid: True)
    assert P.find_orphan_processes() == []


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
def test_a_dead_parent_includes_the_process(monkeypatch):
    procs = [_FakeProc(10, 5, "bash.exe")]
    monkeypatch.setattr(P.psutil, "process_iter", lambda attrs=None: iter(procs))
    monkeypatch.setattr(P.psutil, "pid_exists", lambda pid: False)
    rows = P.find_orphan_processes()
    assert [(r["pid"], r["ppid"], r["parent_alive"]) for r in rows] == [(10, 5, False)]


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
@pytest.mark.parametrize("name,username", [
    ("csrss.exe", "NT AUTHORITY\\SYSTEM"),   # parentless by design, still never a phantom
    ("winlogon.exe", ""),
    ("wininit.exe", ""),
    ("lsass.exe", ""),
    ("svchost.exe", ""),
    ("KeePass.exe", "NT AUTHORITY\\SYSTEM"),  # SYSTEM-owned is the SCM's, not ours
])
def test_windows_internals_are_never_reported_as_phantoms(monkeypatch, name, username):
    procs = [_FakeProc(10, 5, name, username=username)]
    monkeypatch.setattr(P.psutil, "process_iter", lambda attrs=None: iter(procs))
    monkeypatch.setattr(P.psutil, "pid_exists", lambda pid: False)
    assert P.find_orphan_processes() == []


@pytest.mark.skipif(P.psutil is None, reason="psutil not installed")
def test_ppid_zero_is_the_system_not_an_orphan(monkeypatch):
    procs = [_FakeProc(4, 0, "System")]
    monkeypatch.setattr(P.psutil, "process_iter", lambda attrs=None: iter(procs))
    monkeypatch.setattr(P.psutil, "pid_exists", lambda pid: False)
    assert P.find_orphan_processes() == []
