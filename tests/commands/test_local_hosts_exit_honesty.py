"""`navig hosts view` / `hosts edit` must fail when they fail.

- view: the read-error check sat AFTER the --json / --raw branches, so scripting modes
  printed "Permission denied ..." as the file's content and exited 0.
- edit: the failure test was `exit_code != 0 and stderr`, so an editor that fails
  silently (EDITOR=false) fell through with exit 0.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import typer

from navig.commands import local as local_mod


def _ops(content="", edit_result=None):
    return SimpleNamespace(
        get_hosts_file_path=lambda: "/etc/hosts",
        read_hosts_file=lambda: content,
        can_edit_hosts_file=lambda: True,
        open_hosts_in_editor=lambda: edit_result,
    )


@pytest.mark.parametrize("content", ["Permission denied: /etc/hosts", "Hosts file not found: /etc/hosts"])
@pytest.mark.parametrize("mode", [{"json_output": True}, {"plain": True}, {}])
def test_hosts_view_read_error_exits_1_in_every_mode(monkeypatch, capsys, content, mode):
    monkeypatch.setattr(local_mod, "_get_local_ops", lambda: _ops(content=content))

    with pytest.raises(typer.Exit) as exc:
        local_mod.hosts_view(mode)

    assert exc.value.exit_code == 1
    assert '"entries"' not in capsys.readouterr().out, "printed the error as JSON data"


def test_hosts_view_readable_file_still_succeeds_in_json(monkeypatch, capsys):
    monkeypatch.setattr(local_mod, "_get_local_ops", lambda: _ops(content="127.0.0.1 localhost\n"))

    local_mod.hosts_view({"json_output": True})

    assert "localhost" in capsys.readouterr().out


def test_hosts_edit_silent_editor_failure_exits_1(monkeypatch):
    monkeypatch.setattr(
        local_mod, "_get_local_ops",
        lambda: _ops(edit_result=SimpleNamespace(exit_code=1, stderr="", stdout="")),
    )

    with pytest.raises(typer.Exit) as exc:
        local_mod.hosts_edit({})

    assert exc.value.exit_code == 1


def test_hosts_edit_success_does_not_exit(monkeypatch):
    monkeypatch.setattr(
        local_mod, "_get_local_ops",
        lambda: _ops(edit_result=SimpleNamespace(exit_code=0, stderr="", stdout="")),
    )

    local_mod.hosts_edit({})
