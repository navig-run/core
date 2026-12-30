"""``EDITOR="code -w"`` is a command with arguments, not the name of one program."""

from __future__ import annotations

import subprocess
import sys

import pytest

from navig.platform import opener


def _platform(monkeypatch, name: str, on_path: dict[str, str] | None = None) -> None:
    monkeypatch.setattr(opener.sys, "platform", name)
    monkeypatch.setattr(opener.shutil, "which", lambda cmd: (on_path or {}).get(cmd))


@pytest.mark.parametrize("name", ["linux", "win32"])
def test_arguments_are_split(monkeypatch, name):
    _platform(monkeypatch, name)
    assert opener.editor_argv("code -w") == ["code", "-w"]
    assert opener.editor_argv("nano") == ["nano"]
    assert opener.editor_argv("  ") == []


def test_a_quoted_windows_path_keeps_its_backslashes(monkeypatch):
    _platform(monkeypatch, "win32")
    value = r'"C:\Program Files\Vim\vim.exe" -u NONE'
    assert opener.editor_argv(value) == [r"C:\Program Files\Vim\vim.exe", "-u", "NONE"]


def test_an_unquoted_path_with_spaces_is_one_program(monkeypatch):
    path = r"C:\Program Files\Vim\vim.exe"
    _platform(monkeypatch, "win32", {path: path})
    assert opener.editor_argv(path) == [path]


def test_a_windows_cmd_launcher_is_resolved(monkeypatch):
    """`code` is code.cmd there; starting it by bare name raises FileNotFoundError."""
    _platform(monkeypatch, "win32", {"code": r"C:\VS Code\bin\code.CMD"})
    assert opener.editor_argv("code --wait") == [r"C:\VS Code\bin\code.CMD", "--wait"]


def test_an_unbalanced_quote_does_not_raise(monkeypatch):
    _platform(monkeypatch, "linux")
    assert opener.editor_argv("vim 'x") == ["vim 'x"]


def test_ai_memory_edit_accepts_an_editor_with_arguments(tmp_path, monkeypatch):
    from navig.commands import ai

    (tmp_path / "memory").mkdir()
    profile = tmp_path / "memory" / "user_profile.json"
    profile.write_text("{}", encoding="utf-8")
    launched: list[list[str]] = []
    monkeypatch.setattr(ai, "config_dir", lambda: tmp_path)
    monkeypatch.setenv("EDITOR", f'"{sys.executable}" -c pass')
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: launched.append(argv))

    ai.memory_edit()

    assert launched == [[sys.executable, "-c", "pass", str(profile)]]
