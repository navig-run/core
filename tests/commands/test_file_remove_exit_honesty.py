"""Regression: `navig file remove` keeps a declined confirm at exit 0.

`delete_file_cmd()` raises `typer.Exit` itself on every real failure (path not found,
directory without --recursive, JSON mode without --force, a remote `rm` that failed).
Its only `False` return is the operator answering "no" at the interactive confirm — a
user choice, which the CLI convention keeps at exit 0. The command wrapper turned that
`False` into exit 1, so a cancellation read as a failed delete.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import typer

import navig.commands.files_advanced as files_advanced
from navig.commands.files import file_remove


def test_a_declined_confirm_is_not_a_failure(monkeypatch):
    monkeypatch.setattr(files_advanced, "delete_file_cmd", lambda remote, options: False)
    ctx = SimpleNamespace(obj={})

    file_remove(ctx, "/srv/app/old.log", recursive=False, force=False)  # must not raise


def test_a_failed_delete_still_exits_nonzero(monkeypatch):
    def failed(remote, options):
        raise typer.Exit(1)

    monkeypatch.setattr(files_advanced, "delete_file_cmd", failed)
    ctx = SimpleNamespace(obj={})

    with pytest.raises(typer.Exit) as exc:
        file_remove(ctx, "/srv/app/old.log", recursive=False, force=True)
    assert exc.value.exit_code == 1
