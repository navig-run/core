"""`navig file edit` / `navig file remove`: a declined confirmation is not a failure.

`write_file_cmd` and `delete_file_cmd` raise `typer.Exit(1)` themselves on every real
failure; their only `False` return is the operator answering "no" at the prompt. The
command wrappers turned any falsy return into exit 1, so a deliberate cancel read as an
error — contradicting the helpers' own convention that a declined confirm exits 0.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from navig.commands.files import file_app

pytestmark = pytest.mark.unit

_WRITE = "navig.commands.files_advanced.write_file_cmd"
_DELETE = "navig.commands.files_advanced.delete_file_cmd"


def _raise_exit_1(*_a, **_kw):
    raise typer.Exit(1)


def test_edit_declined_confirmation_exits_0():
    with patch(_WRITE, return_value=False):
        result = CliRunner().invoke(file_app, ["edit", "/tmp/x", "--content", "x"], obj={})
    assert result.exit_code == 0, result.output


def test_edit_real_failure_still_exits_1():
    with patch(_WRITE, side_effect=_raise_exit_1):
        result = CliRunner().invoke(file_app, ["edit", "/tmp/x", "--content", "x"], obj={})
    assert result.exit_code == 1, result.output


def test_remove_declined_confirmation_exits_0():
    with patch(_DELETE, return_value=False):
        result = CliRunner().invoke(file_app, ["remove", "/tmp/x"], obj={})
    assert result.exit_code == 0, result.output


def test_remove_real_failure_still_exits_1():
    with patch(_DELETE, side_effect=_raise_exit_1):
        result = CliRunner().invoke(file_app, ["remove", "/tmp/x"], obj={})
    assert result.exit_code == 1, result.output
