"""The gateway must hand the RAW allowlists to the Telegram channel.

``NavigGateway._init_channels`` pre-coerced them with ``[int(u) for u in value if u]``.
For the documented ``navig config set telegram.allowed_users 12345`` (a string) that
iterated CHARACTERS — ``[1, 2, 3, 4, 5]`` — so the owner stayed unauthorized, and a bare
negative ``allowed_groups`` string raised on ``"-"`` so the channel never started. The
channel's own ``coerce_id_set`` only ever saw the damaged value.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from navig.gateway.channels.telegram import TelegramChannel
from navig.gateway.server import NavigGateway

pytestmark = pytest.mark.unit


def _gateway(tg_cfg: dict) -> NavigGateway:
    gw = NavigGateway.__new__(NavigGateway)
    gw.config_manager = SimpleNamespace(global_config={"telegram": tg_cfg})
    gw.router = SimpleNamespace(route_message=None)
    gw.channels = {}
    gw._telegram_approval_responder = lambda: None
    return gw


@pytest.mark.parametrize(
    ("users", "groups", "owner"),
    [
        ("12345", "-100123", 12345),
        ("12345, 678", None, 12345),
        (12345, -100123, 12345),
        (["12345", 678], ["-100123"], 12345),
    ],
)
def test_scalar_allowlists_reach_the_channel_intact(monkeypatch, users, groups, owner) -> None:
    started: list[TelegramChannel] = []
    owners: list[object] = []

    async def _start(self):  # noqa: ANN001
        started.append(self)

    monkeypatch.setattr(TelegramChannel, "start", _start)
    monkeypatch.setattr(
        "navig.messaging.secrets.resolve_telegram_bot_token", lambda _cfg: "t"
    )
    monkeypatch.setattr(
        NavigGateway,
        "_wire_telegram_approvals",
        lambda self, channel, allowed: owners.append(allowed[0] if allowed else None),
    )
    gw = _gateway({"allowed_users": users, "allowed_groups": groups})

    asyncio.run(gw._init_channels())

    assert started, "the channel must start"
    channel = gw.channels["telegram"]
    assert owner in channel.allowed_users
    assert 1 not in channel.allowed_users
    if groups is not None:
        assert -100123 in channel.allowed_groups
    assert int(owners[0]) == owner
