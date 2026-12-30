"""Regression: gateway commands crashed or truncated on nullable / unsent fields.

* `navig gateway status` reads the RAW global config, which keeps `discord:` (None) or
  `comms: false` as-is; the old `.get(k, {}).get(...)` chain raised AttributeError.
* `navig heartbeat status`: `/status` sends `"heartbeat": null` when the gateway has no
  heartbeat runner; `data.get("heartbeat", {})` returned None and `.get` raised.
* `navig queue list --limit N` never sent the limit, so the server's default of 50 capped
  any N above it.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import navig.commands.gateway as gwmod

runner = CliRunner()


class _Resp:
    def __init__(self, status: int, body: object = None):
        self.status_code = status
        self._body = body
        self.text = "" if body is None else json.dumps(body)

    def json(self):
        return self._body


@pytest.mark.parametrize(
    ("token", "detail"), [("", "bot_token missing"), ("1:test", "users=0  groups=0")]
)
def test_gateway_status_tolerates_null_and_scalar_sections(monkeypatch, token, detail):
    class _CM:
        def get_global_config(self):
            return {
                "discord": None,
                "comms": False,
                "telegram": None,
                "whatsapp": None,
                "bridges": "x",
                "email": None,
                "smtp": False,
                "matrix": None,
            }

    import socket
    import urllib.request

    import navig.config as config_mod
    import navig.gateway_client as gwc
    import navig.messaging.secrets as secrets

    monkeypatch.setattr(config_mod, "get_config_manager", lambda: _CM())
    monkeypatch.setattr(secrets, "resolve_telegram_bot_token", lambda *_a, **_k: token)

    def _no_net(*_a, **_k):
        raise OSError("offline in tests")

    monkeypatch.setattr(urllib.request, "urlopen", _no_net)
    monkeypatch.setattr(socket, "create_connection", _no_net)
    monkeypatch.setattr(gwc, "gateway_live_defaults", lambda: (8789, "127.0.0.1"))
    monkeypatch.setattr(gwmod, "_gateway_request_headers", lambda: {})

    res = runner.invoke(gwmod.gateway_app, ["status", "--json"])
    assert res.exit_code == 0, res.output
    rows = {r["channel"]: r for r in json.loads(res.output)}
    assert rows["Discord"]["configured"] is False
    assert rows["Telegram"]["configured"] is bool(token)
    assert rows["Telegram"]["detail"] == detail
    assert rows["WhatsApp"]["configured"] is False


def test_heartbeat_status_with_null_heartbeat_reports_not_running(monkeypatch):
    body = {"ok": True, "data": {"heartbeat": None, "config": None}, "error": None}
    monkeypatch.setattr(gwmod, "_gw_request", lambda *_a, **_k: _Resp(200, body))

    res = runner.invoke(gwmod.heartbeat_app, ["status"])
    assert res.exit_code == 0, res.output
    assert "Heartbeat is not running" in res.output


def test_queue_list_sends_the_requested_limit(monkeypatch):
    paths: list[str] = []

    def fake(method, path, **_k):
        paths.append(path)
        return _Resp(200, {"ok": True, "data": {"tasks": []}, "error": None})

    monkeypatch.setattr(gwmod, "_gw_request", fake)

    res = runner.invoke(gwmod.queue_app, ["list", "--limit", "100", "--status", "queued"])
    assert res.exit_code == 0, res.output
    assert "limit=100" in paths[-1] and "status=queued" in paths[-1]

    res = runner.invoke(gwmod.queue_app, ["list"])
    assert res.exit_code == 0, res.output
    assert "limit=20" in paths[-1]
