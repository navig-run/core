"""``navig system updates|junk|startup|tuneup``: looking never changes anything."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig.commands.system_cmd import system_app
from navig.platform import tuneup as engine

run = CliRunner().invoke
SURE = engine.Upgrade("Git", "Git.Git", "1", "2")
GUESS = engine.Upgrade("OpenAL", "Open.AL", "Unknown", "1.1")


@pytest.fixture
def calls(monkeypatch, tmp_path):
    done: list[str] = []
    monkeypatch.setattr(engine, "list_upgrades", lambda: [SURE, GUESS])
    monkeypatch.setattr(engine, "upgrade", lambda i: done.append(i) or engine.UpgradeResult(i, "updated"))
    (tmp_path / "f").write_bytes(b"12345")
    monkeypatch.setattr(engine, "junk_targets", lambda: [engine.JunkTarget("t", tmp_path, 0)])
    monkeypatch.setattr(engine, "list_startup", lambda: [engine.StartupEntry("Steam", "s", "user", True)])
    monkeypatch.setattr(engine, "set_startup", lambda e, on: done.append(f"{e.name}={on}"))
    monkeypatch.setattr(engine, "top_memory", lambda: [("a.exe", 1, 10)])
    return done


@pytest.mark.parametrize("args", [["updates"], ["junk"], ["startup"], ["tuneup"]])
def test_looking_changes_nothing(calls, tmp_path, args):
    result = run(system_app, args)
    assert result.exit_code == 0, result.output
    assert calls == []
    assert (tmp_path / "f").exists()


def test_apply_updates_the_certain_ones_only(calls):
    assert run(system_app, ["updates", "--apply", "--yes"]).exit_code == 0
    assert calls == ["Git.Git"]


def test_a_guessed_package_updates_when_named(calls):
    assert run(system_app, ["updates", "--apply", "--yes", "--only", "open.al"]).exit_code == 0
    assert calls == ["Open.AL"]


def test_declining_the_question_changes_nothing(calls, tmp_path):
    assert run(system_app, ["updates", "--apply"], input="n\n").exit_code == 1
    assert run(system_app, ["junk", "--apply"], input="n\n").exit_code == 1
    assert calls == []
    assert (tmp_path / "f").exists()


def test_a_failed_update_exits_non_zero(calls, monkeypatch):
    monkeypatch.setattr(engine, "upgrade", lambda i: engine.UpgradeResult(i, "failed", "boom"))
    result = run(system_app, ["updates", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "boom" in result.output


def test_json_apply_refuses_to_run_without_yes(calls, tmp_path):
    for verb in ("updates", "junk"):
        assert run(system_app, [verb, "--apply", "--json"]).exit_code == 1
    assert calls == []
    assert (tmp_path / "f").exists()


def test_junk_apply_reports_what_it_freed(calls, tmp_path):
    result = run(system_app, ["junk", "--apply", "--yes", "--json"])
    assert json.loads(result.output)["bytes"] == 5
    assert not (tmp_path / "f").exists()


def test_one_unknown_startup_name_changes_none(calls):
    assert run(system_app, ["startup", "off", "steam", "zoom"]).exit_code == 1
    assert calls == []
    assert run(system_app, ["startup", "off", "steam"]).exit_code == 0
    assert calls == ["Steam=False"]


def test_the_overview_names_what_it_could_not_check(calls, monkeypatch):
    def broken():
        raise engine.TuneupError("winget is not installed on this computer")

    monkeypatch.setattr(engine, "list_upgrades", broken)
    data = json.loads(run(system_app, ["tuneup", "--json"]).output)
    assert data["updates"] is None
    assert "winget" in data["unknown"]["updates"]
