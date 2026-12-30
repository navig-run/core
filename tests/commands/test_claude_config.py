"""Duplicate keys in ``.claude.json`` are merged without losing history."""
from __future__ import annotations

import json

import pytest

from navig import claude_config as cc

RAW = """{
 "Tips": 1, "tips": 2,
 "projects": {
  "c:/Work/App": {"history": [{"display": "one"}], "flag": false},
  "C:/work/app": {"history": [{"display": "two"}], "flag": true},
  "c:/Work/App": {"history": [{"display": "three"}]}
 }
}"""


def test_merge_keeps_every_history_entry_and_backs_up(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text(RAW, encoding="utf-8")
    assert cc.check(path)
    result = cc.fix(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert list(data["projects"]) == ["c:/Work/App"]
    merged = data["projects"]["c:/Work/App"]
    assert [h["display"] for h in merged["history"]] == ["one", "two", "three"]
    assert merged["flag"] is True
    assert (data["Tips"], data["tips"]) == (1, 2)  # case matters outside project folders
    assert open(result["backup"], encoding="utf-8").read() == RAW
    assert cc.fix(path) == {"fixed": 0, "backup": None}


def test_failed_verification_leaves_the_file(tmp_path, monkeypatch):
    path = tmp_path / ".claude.json"
    path.write_text(RAW, encoding="utf-8")
    monkeypatch.setattr(cc, "_combine", lambda old, new: new)  # a merge that drops data
    with pytest.raises(cc.ClaudeConfigError, match="untouched"):
        cc.fix(path)
    assert path.read_text(encoding="utf-8") == RAW


def test_unreadable_json_is_an_error(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(cc.ClaudeConfigError):
        cc.check(path)


def test_posix_folders_that_differ_in_case_are_two_projects(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text('{"projects": {"/srv/App": {"a": 1}, "/srv/app": {"a": 2}}}', encoding="utf-8")
    assert cc.check(path) == []
