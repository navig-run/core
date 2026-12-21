"""`navig quick <name>` runs the action — the form every piece of its help promised."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

import navig.commands.suggest as suggest

runner = CliRunner()


@pytest.fixture
def runs(monkeypatch):
    calls: list[tuple[str, bool]] = []

    def fake(name: str, dry_run: bool = False) -> bool:
        calls.append((name, dry_run))
        return name != "missing"

    monkeypatch.setattr(suggest, "run_quick_action", fake)
    return calls


def test_a_bare_name_runs_the_action(runs) -> None:
    result = runner.invoke(suggest.quick_app, ["deploy"])
    assert result.exit_code == 0, result.output
    assert runs == [("deploy", False)]


def test_a_bare_name_keeps_its_flags(runs) -> None:
    result = runner.invoke(suggest.quick_app, ["deploy", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert runs == [("deploy", True)]


def test_the_explicit_form_still_works(runs) -> None:
    result = runner.invoke(suggest.quick_app, ["run", "deploy"])
    assert result.exit_code == 0, result.output
    assert runs == [("deploy", False)]


def test_the_groups_own_verbs_are_not_read_as_names(runs, monkeypatch) -> None:
    shown: list[dict] = []
    monkeypatch.setattr(suggest, "show_quick_actions", lambda **kw: shown.append(kw))
    result = runner.invoke(suggest.quick_app, ["list", "--plain"])
    assert result.exit_code == 0, result.output
    assert runs == [] and shown == [{"plain": True, "json_out": False}]


def test_an_action_that_does_not_exist_exits_nonzero(runs) -> None:
    """The runner's False used to be dropped: an unknown action printed an error, exit 0."""
    result = runner.invoke(suggest.quick_app, ["missing"])
    assert result.exit_code == 1
    assert runs == [("missing", False)]
