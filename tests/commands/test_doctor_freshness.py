"""`navig doctor` → Daemon freshness: flag a running daemon that is executing stale code.

Every case is mocked — the real daemon, real git state and real version are never touched.
"""

from __future__ import annotations

from navig.commands import doctor


def _patch_daemon(monkeypatch, *, running=True, state=None):
    import navig.daemon.supervisor as sup

    monkeypatch.setattr(sup.NavigDaemon, "is_running", staticmethod(lambda: running), raising=False)
    monkeypatch.setattr(sup.NavigDaemon, "read_state", staticmethod(lambda: state), raising=False)


# --------------------------------------------------------------------------- stopped


def test_silent_when_daemon_stopped(monkeypatch):
    _patch_daemon(monkeypatch, running=False)
    assert doctor.check_daemon_freshness() == []


# --------------------------------------------------------------------------- git checkout


def test_green_when_boot_commit_matches_disk(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {"commit": "f" * 40, "branch": "main"}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: ("f" * 40, "fffffff"))
    monkeypatch.setattr(doctor, "_git_count", lambda _src, _rng: None)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    icon, ok, text = rows[0]
    assert ok is True and icon == doctor._OK
    assert "running current commit" in text and "main" in text


def test_warns_when_daemon_is_stale(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {"commit": "a" * 40, "branch": "main"}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: ("b" * 40, "bbbbbbb"))
    monkeypatch.setattr(doctor, "_git_count", lambda _src, _rng: 3)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    icon, ok, text = rows[0]
    assert ok is False and icon != doctor._OK, "a stale daemon must never render ✓"
    assert "STALE" in text and "3 commit(s) behind" in text
    assert "restart" in text.lower()


def test_warns_when_boot_commit_missing_old_daemon(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: ("b" * 40, "bbbbbbb"))
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    _icon, ok, text = rows[0]
    assert ok is False and "predates freshness" in text


def test_green_notes_when_disk_is_behind_upstream(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {"commit": "f" * 40, "branch": "main"}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: ("f" * 40, "fffffff"))
    monkeypatch.setattr(doctor, "_git_count", lambda _src, _rng: 5)  # 5 behind upstream
    rows = doctor.check_daemon_freshness()
    _icon, ok, text = rows[0]
    assert ok is True  # the running code == disk, so the daemon itself is fresh …
    assert "5 behind upstream" in text  # … but doctor still nudges to pull


# --------------------------------------------------------------------------- wheel install


def test_pip_install_version_mismatch_is_stale(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {"install": "pip", "version": "3.20.0"}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: None)  # not a git checkout
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "3.24.0", raising=False)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    _icon, ok, text = rows[0]
    assert ok is False and "3.20.0" in text and "3.24.0" in text


def test_pip_install_version_current_is_green(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {"install": "pip", "version": "3.24.0"}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: None)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "3.24.0", raising=False)
    rows = doctor.check_daemon_freshness()
    assert rows and rows[0][1] is True and "3.24.0" in rows[0][2]


def test_silent_when_nothing_determinable(monkeypatch):
    """No git, no version info → say nothing rather than cry wolf."""
    _patch_daemon(monkeypatch, running=True, state={"boot_code": {}})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: None)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "", raising=False)
    assert doctor.check_daemon_freshness() == []


# ------------------------------------------ an installed build (pip/wheel daemon)
#
# A pip-installed daemon records `src` + `install: pip` + version and NEVER a commit.
# Missing-commit used to reach the branch that told the operator to "restart once to
# enable tracking" — advice a restart can never satisfy: it writes the same
# `install: pip`, no commit, so on such an install the row could never go green. That is
# the "warning that can never be cleared" failure mode. Measured on the operator's
# machine 2026-10-20: the runtime venv held a build made from this checkout at 12:57,
# `boot_code = {install: pip, version: 3.27.7, src: site-packages}`.


def _checkout(monkeypatch) -> None:
    """Pretend THIS doctor runs from a git checkout (the developer case)."""
    monkeypatch.setattr(doctor, "_git_head", lambda _src: ("a" * 40, "aaaaaaaa"))
    monkeypatch.setattr(doctor, "_git_count", lambda _src, _rng: None)


def _pip_boot(version: str = "9.9.9") -> dict:
    return {
        "install": "pip",
        "version": version,
        "src": r"C:\navig-runtime\Lib\site-packages",
    }


def test_installed_build_newer_than_core_is_green(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": _pip_boot()})
    _checkout(monkeypatch)
    monkeypatch.setattr(doctor, "_installed_build_time", lambda _b: 1_700_000_000.0)
    monkeypatch.setattr(doctor, "_core_last_change", lambda _src: 1_699_999_000)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "9.9.9", raising=False)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1, rows
    _icon, ok, text = rows[0]
    assert ok is True, f"a build newer than core must be green, got: {text}"
    assert "installed build" in text
    assert "restart once" not in text


def test_installed_build_older_than_core_changes_is_stale(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": _pip_boot()})
    _checkout(monkeypatch)
    monkeypatch.setattr(doctor, "_installed_build_time", lambda _b: 1_700_000_000.0)
    monkeypatch.setattr(doctor, "_core_last_change", lambda _src: 1_700_500_000)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "9.9.9", raising=False)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    _icon, ok, text = rows[0]
    assert ok is False, f"a build older than core must never tick: {text}"
    assert "predates core changes" in text
    assert "install:core" in text
    assert "restart once" not in text, "a restart cannot make a wheel carry a commit"


def test_a_version_mismatch_is_stale_from_a_git_checkout_too(monkeypatch):
    """Before: any missing commit in a checkout claimed the daemon was 'too old to track
    itself'; the real signal — different versions — was never shown."""
    _patch_daemon(monkeypatch, running=True, state={"boot_code": _pip_boot("3.20.0")})
    _checkout(monkeypatch)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "3.24.0", raising=False)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    _icon, ok, text = rows[0]
    assert ok is False
    assert "3.20.0" in text and "3.24.0" in text
    assert "predates freshness" not in text


def test_build_date_unreadable_falls_back_to_a_version_match(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": _pip_boot("9.9.9")})
    _checkout(monkeypatch)
    monkeypatch.setattr(doctor, "_installed_build_time", lambda _b: None)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "9.9.9", raising=False)
    rows = doctor.check_daemon_freshness()
    assert len(rows) == 1
    _icon, ok, text = rows[0]
    assert ok is True, "equal versions are a verified claim even without a build date"
    assert "9.9.9" in text and "wheels carry no commit" in text

def test_compares_against_the_daemons_recorded_source_dir(monkeypatch, tmp_path):
    """Doctor run from worktree B must judge the daemon by the checkout it booted from (A)."""
    daemon_src = tmp_path / "checkout-a" / "core"
    daemon_src.mkdir(parents=True)
    _patch_daemon(
        monkeypatch,
        running=True,
        state={"boot_code": {"commit": "a" * 40, "branch": "main", "src": str(daemon_src)}},
    )
    seen = []

    def fake_head(src):
        seen.append(src)
        return ("a" * 40, "aaaaaaa") if src == daemon_src else ("b" * 40, "bbbbbbb")

    monkeypatch.setattr(doctor, "_git_head", fake_head)
    monkeypatch.setattr(doctor, "_git_count", lambda _src, _rng: None)
    (row,) = doctor.check_daemon_freshness()
    assert seen == [daemon_src]
    assert row[1] is True and "running current commit" in row[2]


def test_a_reinstall_after_boot_is_stale_even_at_the_same_version(monkeypatch):
    boot = {**_pip_boot(), "build_time": 1_700_000_000.0}
    _patch_daemon(monkeypatch, running=True, state={"boot_code": boot})
    _checkout(monkeypatch)
    monkeypatch.setattr(doctor, "_installed_build_time", lambda _b: 1_700_900_000.0)
    monkeypatch.setattr(doctor, "_core_last_change", lambda _src: 1_700_500_000)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "9.9.9", raising=False)
    _icon, ok, text = doctor.check_daemon_freshness()[0]
    assert ok is False and "reinstalled" in text


def test_a_wheel_only_upgrade_is_not_told_to_rebuild(monkeypatch):
    _patch_daemon(monkeypatch, running=True, state={"boot_code": _pip_boot("3.20.0")})
    monkeypatch.setattr(doctor, "_git_head", lambda _src: None)
    import navig as _nav

    monkeypatch.setattr(_nav, "__version__", "3.24.0", raising=False)
    _icon, ok, text = doctor.check_daemon_freshness()[0]
    assert ok is False and "Restart to load it" in text and "npm run" not in text
