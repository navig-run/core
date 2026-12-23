"""A pushed Telegram update is accepted only with the configured webhook secret.

Measured 2026-12-20: `handle_webhook_update` checked the secret only "if configured", and
`POST /telegram/webhook` is registered on every gateway. A bot that long-polls has no
secret, so anything that could reach the port could POST an update. The sender id inside
an update is whatever the sender writes, and the operator's Telegram id is not a secret:
the update ran as the operator.

Beside it, the route remembered an update id before the secret was checked, so a refused
POST carrying the next id made Telegram's real update look like a replay.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from navig.core import incidents
from navig.gateway.channels.telegram import TelegramChannel
from navig.gateway.routes.telegram_webhook import _make_seen_update_ids, _webhook_handler

OWNER_ID = 424242
SECRET = "the-configured-secret"


def _update(update_id: int = 1) -> dict:
    return {
        "update_id": update_id,
        "message": {"from": {"id": OWNER_ID}, "chat": {"id": OWNER_ID}, "text": "/run rm -rf"},
    }


def _channel(tmp_path, **kwargs) -> TelegramChannel:
    from navig.gateway.dedupe import UpdateDedupe

    ch = TelegramChannel("123:FAKE", allowed_users=[OWNER_ID], **kwargs)
    ch._update_dedupe = UpdateDedupe(store_path=tmp_path / "dedupe.json")
    ch._running = True
    ch._process_update = AsyncMock()
    return ch


# ── the channel ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("header", ["", "anything", SECRET])
async def test_a_polling_bot_accepts_no_pushed_update(tmp_path, header) -> None:
    ch = _channel(tmp_path)
    assert ch.webhook_secret is None
    assert await ch.handle_webhook_update(_update(), secret_header=header) is False
    ch._process_update.assert_not_awaited()


async def test_a_webhook_configured_without_a_secret_accepts_none_either(tmp_path) -> None:
    ch = _channel(tmp_path, webhook_url="https://example.com/hook")
    assert await ch.handle_webhook_update(_update()) is False
    ch._process_update.assert_not_awaited()


@pytest.mark.parametrize("header", ["", "wrong", SECRET + "x", SECRET[:-1], "sécret", "\udcff"])
async def test_a_wrong_secret_is_refused_without_crashing(tmp_path, header) -> None:
    ch = _channel(tmp_path, webhook_url="https://example.com/hook", webhook_secret=SECRET)
    assert await ch.handle_webhook_update(_update(), secret_header=header) is False
    ch._process_update.assert_not_awaited()


async def test_the_right_secret_is_accepted(tmp_path) -> None:
    ch = _channel(tmp_path, webhook_url="https://example.com/hook", webhook_secret=SECRET)
    assert await ch.handle_webhook_update(_update(), secret_header=SECRET) is True
    ch._process_update.assert_awaited_once()


async def test_a_refused_update_does_not_poison_the_durable_dedupe(tmp_path) -> None:
    ch = _channel(tmp_path, webhook_url="https://example.com/hook", webhook_secret=SECRET)
    assert await ch.handle_webhook_update(_update(7), secret_header="wrong") is False
    assert await ch.handle_webhook_update(_update(7), secret_header=SECRET) is True
    ch._process_update.assert_awaited_once()


# ── a webhook registered by NAVIG always has a secret ────────────────────────


class _Config:
    """Stands in for navig.core.Config: records what was saved."""

    saved: dict = {}
    fail = False

    def set(self, key, value, scope="global"):  # noqa: A003
        if type(self).fail:
            raise OSError("config is read-only")
        type(self).saved[key] = value

    def save(self, scope="global"):
        return None


@pytest.fixture
def config(monkeypatch):
    import navig.core as core

    _Config.saved = {}
    _Config.fail = False
    monkeypatch.setattr(core, "Config", _Config)
    seen: list[str] = []
    monkeypatch.setattr(incidents, "record", lambda event, **data: seen.append(event))
    _Config.incidents = seen
    return _Config


def _webhook_channel(tmp_path, monkeypatch) -> tuple[TelegramChannel, list[dict]]:
    import navig.brain.telegram_mode as mode

    ch = _channel(tmp_path, webhook_url="https://edge.example.dev/tg/abc123")
    sent: list[dict] = []

    async def api(method, data=None, **kw):
        sent.append({"method": method, **(data or {})})
        return {"ok": True}

    ch._api_call = api
    ch._heal_stale_tenant = lambda: False
    monkeypatch.setattr(mode, "authorize_delivery_mode", lambda *_a, **_k: None)
    return ch, sent


async def test_setup_mints_a_secret_registers_it_and_saves_it(tmp_path, monkeypatch, config) -> None:
    ch, sent = _webhook_channel(tmp_path, monkeypatch)
    await ch._setup_webhook()

    secret = ch.webhook_secret
    assert secret and len(secret) >= 32
    assert sent == [{**sent[0], "method": "setWebhook", "secret_token": secret}]
    assert config.saved == {"telegram.webhook_secret": secret}
    assert config.incidents == [incidents.WEBHOOK_SECRET_MINTED]
    # Telegram now sends it back, and nothing else gets in.
    assert await ch.handle_webhook_update(_update(1), secret_header=secret) is True
    assert await ch.handle_webhook_update(_update(2), secret_header="") is False


async def test_a_configured_secret_is_registered_unchanged(tmp_path, monkeypatch, config) -> None:
    ch, sent = _webhook_channel(tmp_path, monkeypatch)
    ch.webhook_secret = SECRET
    await ch._setup_webhook()
    assert sent[0]["secret_token"] == SECRET
    assert config.saved == {} and config.incidents == []


async def test_a_secret_that_cannot_be_saved_is_still_registered(tmp_path, monkeypatch, config) -> None:
    config.fail = True
    ch, sent = _webhook_channel(tmp_path, monkeypatch)
    await ch._setup_webhook()
    assert sent[0]["secret_token"] == ch.webhook_secret
    assert config.incidents == [], "an incident claimed a save that did not happen"


def test_the_incident_has_an_operator_facing_description() -> None:
    text = incidents.DESCRIPTIONS[incidents.WEBHOOK_SECRET_MINTED]
    assert "telegram.webhook_secret" in text


# ── the route ────────────────────────────────────────────────────────────────


def _post(handler, update: dict, secret: str = ""):
    body = json.dumps(update).encode()
    request = MagicMock()
    request.content_length = len(body)
    request.headers = MagicMock()
    request.headers.get = lambda k, d="": secret if k == "X-Telegram-Bot-Api-Secret-Token" else d
    request.read = AsyncMock(return_value=body)
    return handler(request)


def _gateway(channel) -> MagicMock:
    gw = MagicMock()
    gw.channels = {"telegram": channel}
    gw.channel_registry = None
    return gw


async def test_the_route_refuses_an_update_for_a_polling_bot(tmp_path) -> None:
    ch = _channel(tmp_path)
    handler = _webhook_handler(_gateway(ch), _make_seen_update_ids())
    response = await _post(handler, _update())
    assert response.status == 403
    ch._process_update.assert_not_awaited()


async def test_a_refused_post_cannot_make_the_real_update_look_like_a_replay(tmp_path) -> None:
    ch = _channel(tmp_path, webhook_url="https://example.com/hook", webhook_secret=SECRET)
    seen = _make_seen_update_ids()
    handler = _webhook_handler(_gateway(ch), seen)

    forged = await _post(handler, _update(100), secret="")
    assert forged.status == 403
    assert 100 not in seen

    real = await _post(handler, _update(100), secret=SECRET)
    assert real.status == 200
    ch._process_update.assert_awaited_once()

    replay = await _post(handler, _update(100), secret=SECRET)
    assert replay.status == 200
    ch._process_update.assert_awaited_once()  # an accepted id is still remembered
