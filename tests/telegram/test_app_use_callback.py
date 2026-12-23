"""The ``app_use:`` button toasts the OUTCOME of the switch, not a promise of it.

The toast used to be sent before ``set_active_app`` ran, so a switch that raised
still showed "Switched to ..." to the operator. A stale /apps card must also not
switch to an app deleted since it rendered.
"""

from __future__ import annotations

import pytest

from navig.gateway.channels.telegram import TelegramChannel

pytestmark = pytest.mark.integration


def _channel(monkeypatch, *, switch_raises: bool):
    channel = TelegramChannel(
        bot_token="123:FAKE",
        allowed_users=[42],
        on_message=lambda *args, **kwargs: None,
    )
    calls: list[tuple[str, dict]] = []

    async def _api_call(method, params=None, *a, **kw):
        calls.append((method, params or {}))
        return {"ok": True}

    async def _gate_open(*a, **kw):
        return True

    async def _not_plugin(*a, **kw):
        return False

    async def _noop(*a, **kw):
        return None

    class _Cm:
        def get_active_host(self):
            return "web1"

        def app_exists(self, host, app):
            return True

        def set_active_app(self, name):
            if switch_raises:
                raise RuntimeError("config is read-only")

    monkeypatch.setattr(channel, "_api_call", _api_call)
    monkeypatch.setattr(channel, "_is_user_authorized", lambda *a, **kw: True)
    monkeypatch.setattr(channel, "_reject_disabled_extension_callback", _gate_open)
    monkeypatch.setattr(
        "navig.gateway.channels.telegram_extensions.is_enabled", lambda *a, **kw: False
    )
    monkeypatch.setattr("navig.telegram.plugin_callbacks.dispatch", _not_plugin)
    monkeypatch.setattr("navig.config.get_config_manager", lambda: _Cm())
    monkeypatch.setattr(
        "navig.gateway.channels.telegram_commands.TelegramCommandsMixin._handle_apps_cmd",
        _noop,
    )
    return channel, calls


def _update() -> dict:
    return {
        "callback_query": {
            "id": "cb-1",
            "from": {"id": 42},
            "data": "app_use:shop",
            "message": {"message_id": 7, "chat": {"id": 42, "type": "private"}},
        }
    }


def _toast(calls) -> dict:
    toasts = [p for m, p in calls if m == "answerCallbackQuery"]
    assert len(toasts) == 1, calls
    return toasts[0]


async def test_failed_switch_does_not_toast_success(monkeypatch):
    channel, calls = _channel(monkeypatch, switch_raises=True)
    await channel._process_update(_update())
    toast = _toast(calls)
    assert "Switched" not in toast["text"]
    assert "shop" in toast["text"]


async def test_successful_switch_toasts_success(monkeypatch):
    channel, calls = _channel(monkeypatch, switch_raises=False)
    await channel._process_update(_update())
    assert _toast(calls)["text"] == "✓ Switched to shop"


class _AppsCm:
    def __init__(self, apps: set[str]) -> None:
        self.apps = apps
        self.active: list[str] = []

    def get_active_host(self) -> str:
        return "web1"

    def app_exists(self, host: str, app: str) -> bool:
        return host == "web1" and app in self.apps

    def set_active_app(self, app: str, local: bool = False) -> None:
        self.active.append(app)


async def _tap(monkeypatch, cm: _AppsCm, app: str) -> list[dict]:
    channel = TelegramChannel(
        bot_token="123:FAKE", allowed_users=[42], on_message=lambda *a, **k: None
    )
    answers: list[dict] = []

    async def _api(method, payload=None):
        if method == "answerCallbackQuery":
            answers.append(payload)
        return {"ok": True}

    monkeypatch.setattr(channel, "_api_call", _api)
    monkeypatch.setattr("navig.config.get_config_manager", lambda *a, **k: cm)

    async def _apps_card(self, **_kw):
        return None

    from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

    monkeypatch.setattr(TelegramCommandsMixin, "_handle_apps_cmd", _apps_card)
    await channel._process_update(
        {
            "callback_query": {
                "id": "cb-app-1",
                "data": f"app_use:{app}",
                "from": {"id": 42},
                "message": {"message_id": 9, "chat": {"id": 700, "type": "private"}},
            }
        }
    )
    return answers


async def test_a_deleted_app_is_not_switched_to(monkeypatch) -> None:
    cm = _AppsCm({"shop"})
    answers = await _tap(monkeypatch, cm, "gone")
    assert cm.active == []
    assert [a["text"] for a in answers] == ["✗ gone no longer exists"]


async def test_an_existing_app_is_switched_to(monkeypatch) -> None:
    cm = _AppsCm({"shop"})
    answers = await _tap(monkeypatch, cm, "shop")
    assert cm.active == ["shop"]
    assert [a["text"] for a in answers] == ["✓ Switched to shop"]
