"""An empty ``telegram.require_auth`` must keep authentication ON.

Every startup path (gateway server, telegram worker, messaging registry, channel
factory, deck routes) passes the raw config value. ``TelegramChannel`` stored it
unchanged and tested ``if not self.require_auth``, so an accidentally empty YAML/CLI
value (``""``) opened the bot to every user — and the same raw value skipped the
Deck allowlist. Both surfaces now normalize through ``coerce_fail_closed``.
"""

from __future__ import annotations

import pytest

from navig.core.coerce import coerce_fail_closed
from navig.gateway.channels.telegram import TelegramChannel
from navig.gateway.deck import auth as deck_auth

pytestmark = pytest.mark.unit

CASES = [
    (None, True),
    ("", True),
    ("   ", True),
    ("maybe", True),
    (True, True),
    ("true", True),
    (False, False),
    ("false", False),
    ("off", False),
    (0, False),
]


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_coerce_fail_closed(raw: object, expected: bool) -> None:
    assert coerce_fail_closed(raw) is expected


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_telegram_channel_normalizes_require_auth(raw: object, expected: bool) -> None:
    channel = TelegramChannel("t", allowed_users=[1], require_auth=raw)  # type: ignore[arg-type]

    assert channel.require_auth is expected
    # The verdict that matters: a stranger is refused unless auth was turned OFF.
    assert channel._is_user_authorized(2, chat_id=2, is_group=False) is (not expected)


@pytest.fixture
def restore_deck_config():
    saved = dict(deck_auth._deck_config)
    yield
    deck_auth._deck_config.clear()
    deck_auth._deck_config.update(saved)


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_deck_auth_normalizes_require_auth(raw: object, expected: bool, restore_deck_config) -> None:
    deck_auth.configure_deck_auth(bot_token="t", allowed_users=[1], require_auth=raw)  # type: ignore[arg-type]

    assert deck_auth._deck_config["require_auth"] is expected
