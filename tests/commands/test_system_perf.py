"""``navig system perf`` and the ``win_perf_tuner`` tool over the same engine."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import navig
from navig.commands.system_cmd import system_app
from navig.platform import perf_tuner as engine

run = CliRunner().invoke
MASK = engine.Finding("menu", "fx", "Menus", b"\x9e", False, False, "sign out")


@pytest.fixture
def calls(monkeypatch):
    done: list[str] = []

    def act(verb):
        def change(target="all", *, dry_run=False):
            if dry_run:
                return [engine.Change("menu", "fx", "Menus", "preview")]
            done.append(f"{verb} {target}")
            return [engine.Change("menu", "fx", "Menus", "changed", after="sign out")]

        return change

    monkeypatch.setattr(engine, "scan", lambda target="all": [MASK])
    monkeypatch.setattr(engine, "apply", act("apply"))
    monkeypatch.setattr(engine, "revert", act("revert"))
    return done


@pytest.mark.parametrize("args", [[], ["apply", "--dry-run"], ["revert", "--dry-run"]])
def test_looking_changes_nothing(calls, args):
    result = run(system_app, ["perf", *args])
    assert result.exit_code == 0, result.output
    assert "Menus" in result.output
    assert calls == []


def test_it_asks_first(calls):
    assert run(system_app, ["perf", "apply"], input="n\n").exit_code == 1
    assert calls == []
    assert run(system_app, ["perf", "apply", "--target", "fx"], input="y\n").exit_code == 0
    assert run(system_app, ["perf", "revert", "--yes"]).exit_code == 0
    assert calls == ["apply fx", "revert all"]


def test_json_never_asks(calls):
    assert run(system_app, ["perf", "apply", "--json"]).exit_code == 1
    assert calls == []
    result = run(system_app, ["perf", "apply", "--json", "--yes"])
    assert json.loads(result.output)["changes"][0]["status"] == "changed"
    assert json.loads(run(system_app, ["perf", "--json"]).output)["settings"][0]["current"] == "9e"


def test_a_failed_change_exits_non_zero(calls, monkeypatch):
    def apply(target="all", *, dry_run=False):
        return [engine.Change("menu", "fx", "Menus", "preview" if dry_run else "failed", "denied")]

    monkeypatch.setattr(engine, "apply", apply)
    result = run(system_app, ["perf", "apply", "--yes"])
    assert result.exit_code == 1
    assert "denied" in result.output


def test_an_engine_error_is_one_line(calls, monkeypatch):
    def scan(target="all"):
        raise engine.TuneupError("these settings exist on Windows only")

    monkeypatch.setattr(engine, "scan", scan)
    result = run(system_app, ["perf"])
    assert result.exit_code == 1
    assert "Windows only" in result.output


@pytest.fixture
def worker(monkeypatch):
    path = Path(navig.__file__).parent / "builtin" / "tools" / "win_perf_tuner" / "worker.py"
    monkeypatch.syspath_prepend(str(path.parents[1] / "_lib"))
    spec = importlib.util.spec_from_file_location("win_perf_tuner_worker", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_tool_answers_in_json(calls, worker):
    scan = worker.HANDLERS["scan"]({})
    assert scan["ok"] is True
    assert json.loads(json.dumps(scan))["data"]["settings"][0]["current"] == "9e"
    assert worker.HANDLERS["apply"]({"target": "fx", "dry_run": True})["ok"] is True
    assert calls == []
    assert worker.HANDLERS["apply"]({"target": "fx"})["ok"] is True
    assert calls == ["apply fx"]


def test_the_tool_reports_a_partial_failure(calls, worker, monkeypatch):
    change = engine.Change("menu", "fx", "Menus", "failed", "denied")
    monkeypatch.setattr(engine, "revert", lambda target, dry_run: [change])
    answer = worker.HANDLERS["revert"]({})
    assert answer["ok"] is False
    assert answer["errors"] == ["Menus: denied"]
    assert answer["data"]["settings"][0]["status"] == "failed"
