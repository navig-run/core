"""The setup screen reports a Telegram bot wherever the bot itself finds its token.

A live brain ran its bot from a legacy vault credential while `/api/deck/social/status`
said `connected: false`, so NAVIG OS offered to set up a bot that already existed.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("aiohttp")

from navig.gateway.deck.routes import social
from navig.messaging import secrets

TOKEN = "123456:test-token"


@pytest.fixture()
def no_token(monkeypatch):
    """Every place a token can live is empty; a test then fills exactly one."""
    for name in ("vault", "legacy_store", "env_file"):
        monkeypatch.setattr(secrets, f"_resolve_telegram_token_from_{name}", lambda: "")
    for var in ("NAVIG_TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    class _Empty:
        global_config: dict = {}

        def get(self, _key, default=None):
            return default

    monkeypatch.setattr("navig.config.get_config_manager", lambda *a, **k: _Empty())
    monkeypatch.setattr(social, "_get_config_manager", lambda: _Empty())


@pytest.mark.parametrize("store", ["vault", "legacy_store", "env_file"])
def test_a_bot_is_detected_in_every_store_the_bot_reads(no_token, monkeypatch, store):
    monkeypatch.setattr(secrets, f"_resolve_telegram_token_from_{store}", lambda: TOKEN)
    snapshot = social.social_status_snapshot()
    assert snapshot["telegram"]["connected"] is True
    assert TOKEN not in json.dumps(snapshot)


def test_no_token_anywhere_still_offers_setup(no_token):
    assert social.social_status_snapshot()["telegram"]["connected"] is False


def test_a_broken_lookup_falls_back_to_the_config_key(no_token, monkeypatch):
    def boom():
        raise RuntimeError("vault locked")

    monkeypatch.setattr(secrets, "resolve_telegram_bot_token", boom)
    monkeypatch.setattr(
        social, "_cfg_get", lambda _c, k, d=None: TOKEN if k == "telegram.bot_token" else d
    )
    assert social._bot_connected(None) == (True, None)
