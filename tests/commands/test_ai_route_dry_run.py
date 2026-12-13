"""``navig ai route`` — the dry run classifies, picks a slot and prices it, offline.

The command exists to answer "what would this cost and why" without spending a
token, so the tests pin the three properties that make it trustworthy:

* the class comes from ``routing_strategy`` and carries its signals,
* the slot comes from the CONFIGURED model (not a guess) and the price is the
  meter's own table, so the number can never be cheaper than `navig cost`,
* ``--json`` is one parseable document with nothing else on stdout.

Config is stubbed, never read: a test that resolves the operator's real
``~/.navig/config.yaml`` slots would report one machine's routing on every run.
"""

from __future__ import annotations

import json

from typer.testing import CliRunner

from navig.commands import ai as ai_cmd


def _route_config(monkeypatch, models: dict) -> None:
    """Point `_get_config` at a fixed routing block instead of the live config.

    setattr, not a direct assignment: the module global must come back after the
    test, or every later test in the session routes through this stub.
    """

    class _Cfg:
        global_config = {
            "ai": {
                "routing": {
                    "enabled": True,
                    "mode": "rules_then_fallback",
                    "models": models,
                }
            }
        }

    monkeypatch.setattr(ai_cmd, "_get_config", lambda: _Cfg())


def _invoke(*args: str) -> str:
    result = CliRunner().invoke(ai_cmd.ai_app, list(args), env={"COLUMNS": "160"})
    assert result.exit_code == 0, result.output
    return result.output


def _deepseek_slots() -> dict:
    return {
        "small": {"provider": "deepseek", "model": "deepseek-flash"},
        "big": {"provider": "deepseek", "model": "deepseek-v4-pro"},
        "coder_big": {"provider": "deepseek", "model": "deepseek-flash"},
    }


def test_route_reports_class_slot_and_the_meter_price(monkeypatch):
    _route_config(monkeypatch, _deepseek_slots())

    out = _invoke("route", "refactor", "this", "function", "to", "be", "async")

    assert "class" in out and "slot" in out and "price" in out
    # the slot is the CONFIGURED model, and deepseek-flash is a priced row:
    # 0.15 in / 0.60 out per 1M (api-docs.deepseek.com, audited 2026-10-18)
    assert "deepseek-flash" in out
    assert "$0.15" in out and "$0.60" in out
    # the confidence is part of the claim, not a bare tier word
    assert "confidence" in out


def test_explain_names_the_signals_and_where_the_price_came_from(monkeypatch):
    _route_config(monkeypatch, _deepseek_slots())

    out = _invoke("route", "--explain", "refactor", "this", "function")

    assert "signals" in out, "--explain must show what earned the class"
    assert "reason" in out, "--explain must show why that slot"
    assert "PRICE_TABLE['deepseek-flash']" in out, "the price source is named, not implied"
    assert "config" in out and "routing on" in out


def test_json_is_one_parseable_document_with_no_prose(monkeypatch):
    _route_config(monkeypatch, _deepseek_slots())

    result = CliRunner().invoke(
        ai_cmd.ai_app,
        ["route", "--json", "refactor", "this", "function"],
        env={"COLUMNS": "160"},
    )
    assert result.exit_code == 0, result.output

    payload = json.loads(result.stdout)  # a single document — any narration breaks this
    assert set(payload) == {"prompt", "class", "slot", "price", "provider"}
    # code keywords route to coder_big, and coder_big is deepseek-flash here
    assert payload["slot"]["model"] == "deepseek-flash"
    # the priced row FOLLOWS the slot — the meter can never bill a different model
    assert payload["price"]["key"] == payload["slot"]["model"]
    assert payload["price"]["input_per_m"] == 0.15
    assert isinstance(payload["class"]["signals"], list)


def test_an_unconfigured_slot_says_so_instead_of_crashing(monkeypatch):
    _route_config(monkeypatch, {})

    out = _invoke("route", "anything", "at", "all")

    assert "no model configured" in out
    assert "no model to price" in out
