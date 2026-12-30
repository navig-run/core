"""`navig notify gate`: a failed check closes it, an untried channel is not called proven."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig.commands.notify import notify_app
from navig.notify import gate, health, prefs


@pytest.fixture
def setup(monkeypatch):
    state = {
        "daemon": True,
        "channels": ["deck", "telegram"],
        "records": {"telegram": {"ok": True, "detail": ""}},
        "probes": {"enabled": "true", "poll_seconds": "300", "urls": ["https://a.example", {"name": "no-url"}]},
    }

    class Config:
        @property
        def global_config(self):
            return {"monitors": {"site_probes": state["probes"]}}

    monkeypatch.setattr("navig.commands.doctor._health_answers", lambda *_a, **_k: state["daemon"])
    monkeypatch.setattr("navig.gateway_client.gateway_live_defaults", lambda *_a, **_k: (8789, "127.0.0.1"))
    monkeypatch.setattr(prefs, "enabled_channels", lambda _key: state["channels"])
    monkeypatch.setattr(health, "snapshot", lambda: state["records"])
    monkeypatch.setattr("navig.config.ConfigManager", Config)
    return state


def _statuses(**kwargs):
    return [c.status for c in gate.run_checks(**kwargs)]


def test_open_when_everything_holds(setup):
    assert _statuses() == ["pass"] * 5
    # The entry with no url is one the monitor drops, so it is not counted as a site.
    assert _statuses(min_sites=2)[-1] == "fail"


def test_app_only_route_and_failing_channel_close_it(setup):
    setup["channels"] = ["deck"]
    assert _statuses()[1] == "fail"
    setup["channels"] = ["telegram"]
    setup["records"] = {"telegram": {"ok": False, "detail": "401"}}
    assert _statuses()[1] == "fail"
    setup["records"] = {}
    assert _statuses()[1] == "warn"


def test_a_site_with_its_own_slow_interval_is_not_covered(setup):
    setup["probes"] = {
        "enabled": True, "poll_seconds": 60,
        "urls": [{"url": "https://pay.example", "label": "pay", "poll_seconds": 3600}],
    }
    check = gate.run_checks()[-1]
    assert check.status == "fail" and "every 3600 s" in check.detail
    setup["probes"]["urls"].append("https://site.example")
    assert gate.run_checks()[-1].status == "pass"


def test_command_exits_one_when_closed(setup):
    assert CliRunner().invoke(notify_app, ["gate", "--json"]).exit_code == 0
    setup["daemon"] = False
    setup["probes"] = {"enabled": "false"}
    result = CliRunner().invoke(notify_app, ["gate", "--json"])
    payload = json.loads(result.stdout)
    assert result.exit_code == 1 and payload["open"] is False
    assert [c["status"] for c in payload["checks"]] == ["fail", "pass", "fail", "fail", "fail"]
