"""`navig repo ui-health` — the nightly interface-health runner (navig/commands/repo_ui_health.py)."""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from navig.commands import repo_ui_health as uih


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 12, 2, 3, 0), datetime(2026, 12, 12, 2, 15)),  # task fires at :03
        (datetime(2026, 12, 12, 2, 15, 0), None),  # inside the window
        (datetime(2026, 12, 12, 2, 18, 59), None),
        (datetime(2026, 12, 12, 2, 19, 0), datetime(2026, 12, 12, 3, 15)),  # missed it
        (datetime(2026, 12, 12, 23, 40, 0), datetime(2026, 12, 13, 0, 15)),  # rolls over midnight
    ],
)
def test_waits_for_the_sweep_free_window(now, expected):
    assert uih.next_window_start(now) == expected


def test_a_real_directory_is_not_a_link(tmp_path):
    d = tmp_path / "node_modules"
    d.mkdir()
    assert not uih.is_junction(d)
    assert uih.remove_link(d) is False
    assert d.is_dir(), "a real node_modules must never be removed"


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are a Windows construct")
def test_a_leftover_junction_is_removed_and_its_target_survives(tmp_path):
    # The 2026-12-11 failure: the nightly worktree's node_modules was a junction to the
    # main checkout's. Removing it must delete the LINK and nothing behind it.
    import _winapi

    target = tmp_path / "main-checkout-node_modules"
    (target / "pkg").mkdir(parents=True)
    (target / "pkg" / "index.js").write_text("// real file", encoding="utf-8")
    link = tmp_path / "worktree" / "node_modules"
    link.parent.mkdir()
    _winapi.CreateJunction(str(target), str(link))

    assert uih.is_junction(link)
    assert uih.remove_link(link) is True
    assert not link.exists()
    assert (target / "pkg" / "index.js").read_text(encoding="utf-8") == "// real file"


def test_dependencies_install_frozen_in_apps_os(tmp_path, monkeypatch):
    (tmp_path / "apps" / "os").mkdir(parents=True)
    monkeypatch.setattr(uih, "bun_executable", lambda: "bun")
    calls = []

    def run(cmd, cwd):
        calls.append((cmd, cwd))
        return subprocess.CompletedProcess(cmd, 0)

    result = uih.prepare_dependencies(tmp_path, run=run)
    assert result == {"junction_removed": False, "install_rc": 0, "error": None}
    assert calls == [(["bun", "install", "--frozen-lockfile"], str(tmp_path / "apps" / "os"))]


def test_no_bun_is_reported_not_skipped(tmp_path, monkeypatch):
    (tmp_path / "apps" / "os").mkdir(parents=True)
    monkeypatch.setattr(uih, "bun_executable", lambda: None)
    result = uih.prepare_dependencies(tmp_path, run=lambda *a, **k: pytest.fail("must not run"))
    assert result["error"] == "bun not found" and result["install_rc"] is None


def test_report_runs_the_script_in_the_checkout(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "os-ui-health.mjs").write_text("", encoding="utf-8")
    seen = {}

    def run(cmd, cwd):
        seen.update(cmd=cmd, cwd=cwd)
        return subprocess.CompletedProcess(cmd, 3)

    out = tmp_path / "out"
    assert uih.run_report(tmp_path, "light", out, run=run) == 3
    assert seen["cwd"] == str(tmp_path)
    assert seen["cmd"] == [
        "node",
        str(Path("scripts") / "os-ui-health.mjs"),
        "--mode",
        "light",
        "--out-dir",
        str(out),
    ]


def test_a_checkout_without_the_script_fails_loudly(tmp_path):
    with pytest.raises(FileNotFoundError):
        uih.run_report(
            tmp_path, "dark", tmp_path / "out", run=lambda *a, **k: pytest.fail("must not run")
        )


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@pytest.fixture
def repo_with_worktree(tmp_path, monkeypatch):
    """A real repository with one linked worktree; tmp_path may sit inside another repo."""
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q")
    _git(
        main,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
    )
    wt = main / ".dev" / "worktrees" / "nightly"
    _git(main, "worktree", "add", "-q", "--detach", str(wt))
    return main, wt


def test_checkout_root_is_the_worktree_not_the_main_tree(repo_with_worktree):
    # 2026-12-13: --repo <worktree> measured the MAIN checkout; 179 of 180 surfaces "drifted".
    main, wt = repo_with_worktree
    assert uih.checkout_root(wt) == wt.resolve()
    assert uih.checkout_root(wt) != main.resolve()
    assert uih.checkout_root(main) == main.resolve()


def test_checkout_root_outside_a_repository_is_none(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"  # git stops BELOW a ceiling, so start under it
    plain.mkdir()
    assert uih.checkout_root(plain) is None


def test_ui_health_measures_the_checkout_it_was_given(repo_with_worktree, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    _main, wt = repo_with_worktree
    seen = {}

    def fake_report(root, mode, out, **_):
        seen.update(root=root, mode=mode, out=out)
        return 0

    monkeypatch.setattr(uih, "run_report", fake_report)
    result = CliRunner().invoke(
        repo_app, ["ui-health", "--repo", str(wt), "--no-wait", "--no-install", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert seen["root"] == wt.resolve()
    assert seen["out"] == wt.resolve() / ".dev" / "reports" / "nightly"


def test_ui_health_accepts_the_whole_app_mode_and_refuses_an_unknown_one(repo_with_worktree, monkeypatch):
    """The nightly "(app)" task runs `--mode app` — the whole-app matrix the per-surface
    passes cannot see (22 of 35 app shots drifted unnoticed, 2026-12-13)."""
    from typer.testing import CliRunner

    from navig.commands.repo import repo_app

    _main, wt = repo_with_worktree
    seen = {}

    def fake_report(root, mode, out, **_):
        seen["mode"] = mode
        return 0

    monkeypatch.setattr(uih, "run_report", fake_report)
    args = ["ui-health", "--repo", str(wt), "--no-wait", "--no-install", "--json", "--mode"]
    ok = CliRunner().invoke(repo_app, [*args, "app"])
    assert ok.exit_code == 0, ok.output
    assert seen["mode"] == "app"
    assert uih.report_command(wt, "app", wt / "out")[2:4] == ["--mode", "app"]

    bad = CliRunner().invoke(repo_app, [*args, "sepia"])
    assert bad.exit_code == 2, bad.output
