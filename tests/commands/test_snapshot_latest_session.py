"""Regression: `navig history files` finds a file's versions when --session is omitted.

The default session used to be the newest gateway ``/sessions`` key. The only
file-history writer (``operation_recorder``) keys checkpoints by the operation
record id, so that key named a directory that never received a backup — and the
gateway body is a ``json_ok`` envelope the lookup never unwrapped, so it always
came back empty anyway. Every `versions|diff|restore <file>` without ``--session``
reported nothing although the history was on disk.

The default now comes from the file-history store: the session directory that
holds the newest stored version of the requested file.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

import navig.file_history as fh
from navig.commands.snapshot import _latest_session, files_app


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = fh.FileHistoryStore(cache_dir=tmp_path / "file-cache")
    (tmp_path / "file-cache").mkdir()
    monkeypatch.setattr(s, "_is_enabled", lambda: True)
    monkeypatch.setattr(fh, "get_file_history_store", lambda: s)
    return s


def _edit(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def test_versions_without_session_lists_a_record_id_checkpoint(store, tmp_path):
    """THE regression: checkpointed under an operation record id, listed with no --session."""
    target = tmp_path / "app.conf"
    _edit(target, "v1\n")
    store.checkpoint(target, "op-record-1", turn_id="op-record-1")

    res = CliRunner().invoke(files_app, ["versions", str(target), "--json"])

    assert res.exit_code == 0, res.output
    assert "op-record-1" in res.output


def test_picks_the_session_with_the_newest_version_of_that_file(store, tmp_path):
    target = tmp_path / "app.conf"
    _edit(target, "v1\n")
    old = store.checkpoint(target, "op-old", turn_id="op-old")
    new = store.checkpoint(target, "op-new", turn_id="op-new")
    os.utime(old, (1_000_000, 1_000_000))
    os.utime(new, (2_000_000, 2_000_000))
    # A newer checkpoint of a DIFFERENT file must not win.
    other = tmp_path / "other.txt"
    _edit(other, "x\n")
    store.checkpoint(other, "op-other", turn_id="op-other")

    assert _latest_session(store, str(target)) == "op-new"


def test_none_when_the_file_has_no_stored_version(store, tmp_path):
    assert _latest_session(store, str(tmp_path / "never.txt")) is None
