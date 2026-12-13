"""`navig file list` / `--tree` on the local Windows machine, and exit honesty everywhere.

Measured on a clean Windows 11 VM with the README's local-mode steps: `navig file list ~`
answered "'ls' is not recognized", `--tree` answered "FIND: Parameter format not correct"
and "'head' is not recognized" — POSIX pipelines sent through cmd — and both exited 0.
A local Windows host is now listed in Python; a remote listing's failure is its exit code.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import typer

import navig.commands.files_advanced as fa

pytestmark = pytest.mark.unit


@pytest.fixture
def local_windows(monkeypatch):
    import sys

    monkeypatch.setattr(sys, "platform", "win32")
    cm = SimpleNamespace(is_local_host=lambda _h: True, load_host_config=lambda _h: {})
    monkeypatch.setattr("navig.config.get_config_manager", lambda: cm)
    monkeypatch.setattr("navig.cli.recovery.require_active_host", lambda *a, **k: "localhost")

    def _no_shell(*_a, **_k):
        raise AssertionError("a local Windows listing must not run a shell command")

    monkeypatch.setattr(
        "navig.remote.RemoteOperations",
        lambda *_a, **_k: SimpleNamespace(execute_command=_no_shell),
    )


@pytest.fixture
def tree_dir(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("x", encoding="utf-8")
    (tmp_path / "readme.txt").write_text("hello", encoding="utf-8")
    (tmp_path / ".hidden").write_text("", encoding="utf-8")
    return tmp_path


def test_list_on_local_windows_lists_without_a_shell(local_windows, tree_dir, capsys):
    fa.list_dir_cmd(str(tree_dir), {"raw": True})
    out = capsys.readouterr().out
    assert "docs" in out and "readme.txt" in out
    assert ".hidden" not in out


def test_list_all_shows_dotfiles(local_windows, tree_dir, capsys):
    fa.list_dir_cmd(str(tree_dir), {"raw": True}, all=True)
    assert ".hidden" in capsys.readouterr().out


def test_list_json_on_local_windows(local_windows, tree_dir, capsys):
    fa.list_dir_cmd(str(tree_dir), {"json": True})
    payload = json.loads(capsys.readouterr().out)
    names = {e["name"]: e for e in payload["entries"]}
    assert payload["success"] is True
    assert names["docs"]["type"] == "d"
    assert names["readme.txt"]["type"] == "f" and names["readme.txt"]["size"] == 5


def test_tree_on_local_windows(local_windows, tree_dir, capsys):
    fa.tree_cmd(str(tree_dir), {"raw": True}, depth=2)
    out = capsys.readouterr().out
    assert "docs" in out and "guide.md" in out and "readme.txt" in out


def test_tree_dirs_only(local_windows, tree_dir, capsys):
    fa.tree_cmd(str(tree_dir), {"raw": True}, depth=2, dirs_only=True)
    out = capsys.readouterr().out
    assert "docs" in out and "readme.txt" not in out


def test_a_missing_directory_exits_nonzero(local_windows, tmp_path):
    with pytest.raises(typer.Exit) as exc:
        fa.list_dir_cmd(str(tmp_path / "nope"), {"raw": True})
    assert exc.value.exit_code == 1


@pytest.mark.parametrize("fn", [fa.list_dir_cmd, fa.tree_cmd])
def test_a_failed_remote_listing_exits_with_its_status(monkeypatch, fn):
    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    cm = SimpleNamespace(is_local_host=lambda _h: False, load_host_config=lambda _h: {})
    monkeypatch.setattr("navig.config.get_config_manager", lambda: cm)
    monkeypatch.setattr("navig.cli.recovery.require_active_host", lambda *a, **k: "web-01")
    monkeypatch.setattr(
        "navig.remote.RemoteOperations",
        lambda *_a, **_k: SimpleNamespace(
            execute_command=lambda *a, **k: SimpleNamespace(returncode=2, stdout="", stderr="")
        ),
    )
    with pytest.raises(typer.Exit) as exc:
        fn("/missing", {"raw": True})
    assert exc.value.exit_code == 2
