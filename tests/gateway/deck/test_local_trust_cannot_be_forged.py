"""A request is "local" because of the socket it arrived on, never because a header says so.

Measured 2026-12-20: `_request_is_local` read `X-Forwarded-For` / `CF-Connecting-IP` /
`True-Client-IP` before it looked at the socket peer, and believed the first value. So any
machine that could reach the port could send `X-Forwarded-For: 127.0.0.1` and be treated
as the operator's own desktop: every `/api/deck/*` route with no credential. The brain
listens on every interface on purpose, so "can reach the port" is the whole LAN.

Two more shapes of the same fault, behind a local reverse proxy (socket peer loopback):

* a proxy that APPENDS to `X-Forwarded-For` forwards `127.0.0.1, <real client>` when the
  client sent the header itself, and the first hop was the one believed;
* a proxy passes a client's own `CF-Connecting-IP: 127.0.0.1` through untouched, and that
  header was read before `X-Forwarded-For`.

The rule now: the peer must be loopback, and every address any forwarding header claims
must be loopback too. One address that is not loopback, or cannot be parsed, makes the
request remote.
"""

from __future__ import annotations

import pytest

from navig.gateway.deck.auth import (
    _DEV_BYPASS_SENTINEL,
    _get_user_id,
    _request_is_local,
    configure_deck_auth,
    is_trusted_local_caller,
)

LAN_PEER = "192.168.1.50"


class _Req:
    """What the auth helpers read from an aiohttp request, and nothing else."""

    def __init__(self, headers: dict | None = None, remote: str | None = "127.0.0.1"):
        self.headers = headers or {}
        self.remote = remote
        self.query: dict = {}
        self.path = "/api/deck/status"
        self.method = "GET"
        self._store: dict = {}

    def __setitem__(self, key, value):
        self._store[key] = value

    def __getitem__(self, key):
        return self._store[key]

    def get(self, key, default=None):
        return self._store.get(key, default)


@pytest.fixture(autouse=True)
def _open_deck():
    """The default posture: no telegram lock, no dev mode, an api key nobody presents."""
    configure_deck_auth(
        bot_token="123456:test-bot-token",
        allowed_users=[],
        require_auth=True,
        dev_mode=False,
        auth_max_age=3600,
        api_key="navig_" + "k" * 40,
        telegram_only=False,
    )


FORGED_FROM_THE_NETWORK = [
    {"X-Forwarded-For": "127.0.0.1"},
    {"X-Forwarded-For": "::1"},
    {"X-Forwarded-For": "127.0.0.1, 127.0.0.1"},
    {"CF-Connecting-IP": "127.0.0.1"},
    {"True-Client-IP": "::1"},
    {"X-Real-IP": "127.0.0.1"},
    {"Forwarded": "for=127.0.0.1"},
    {},
]


@pytest.mark.parametrize("headers", FORGED_FROM_THE_NETWORK)
def test_a_network_peer_is_never_local_whatever_it_claims(headers) -> None:
    req = _Req(headers=headers, remote=LAN_PEER)
    assert _request_is_local(req) is False
    assert is_trusted_local_caller(req) is False
    assert _get_user_id(req) is None, "a forged header granted operator access"


BEHIND_A_LOCAL_PROXY = [
    # The proxy appended the real client to a list the client started.
    {"X-Forwarded-For": "127.0.0.1, 203.0.113.9"},
    {"X-Forwarded-For": "203.0.113.9, 127.0.0.1"},
    # The client's own header passed through; the proxy stated the truth beside it.
    {"CF-Connecting-IP": "127.0.0.1", "X-Forwarded-For": "203.0.113.9"},
    {"True-Client-IP": "127.0.0.1", "X-Real-IP": "203.0.113.9"},
    {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "203.0.113.9"},
    {"X-Forwarded-For": "127.0.0.1", "Forwarded": 'for="[2001:db8::7]:4711";proto=https'},
    # A proxy that only speaks one dialect.
    {"X-Real-IP": "203.0.113.9"},
    {"Forwarded": "for=203.0.113.9"},
    {"Forwarded": "for=127.0.0.1, for=203.0.113.9"},
    # Not an address at all: unknown is not local.
    {"X-Forwarded-For": "localhost"},
    {"X-Forwarded-For": "unknown"},
    {"Forwarded": "for=_hidden"},
    {"CF-Connecting-IP": "127.0.0.1.evil.example"},
]


@pytest.mark.parametrize("headers", BEHIND_A_LOCAL_PROXY)
def test_one_address_that_is_not_loopback_makes_a_proxied_request_remote(headers) -> None:
    req = _Req(headers=headers, remote="127.0.0.1")
    assert _request_is_local(req) is False
    assert _get_user_id(req) is None


GENUINELY_LOCAL = [
    ("127.0.0.1", {}),
    ("::1", {}),
    ("::ffff:127.0.0.1", {}),
    # The Next dev-server rewrite and other same-machine proxies.
    ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}),
    ("127.0.0.1", {"X-Forwarded-For": "::1"}),
    ("::1", {"X-Forwarded-For": "::ffff:127.0.0.1, 127.0.0.1"}),
    ("127.0.0.1", {"X-Forwarded-For": "127.0.0.1:53124"}),
    ("127.0.0.1", {"X-Forwarded-For": "[::1]:53124"}),
    ("127.0.0.1", {"X-Real-IP": "127.0.0.1", "X-Forwarded-For": "127.0.0.1"}),
    ("127.0.0.1", {"Forwarded": 'for="[::1]:4711";proto=http'}),
    ("127.0.0.1", {"X-Forwarded-For": "  "}),
]


@pytest.mark.parametrize(("remote", "headers"), GENUINELY_LOCAL)
def test_the_operators_own_machine_is_still_local(remote, headers) -> None:
    req = _Req(headers=headers, remote=remote)
    assert _request_is_local(req) is True
    assert _get_user_id(req) == _DEV_BYPASS_SENTINEL


@pytest.mark.parametrize("remote", [None, "", "not-an-address"])
def test_an_unknown_peer_is_not_local(remote) -> None:
    assert _request_is_local(_Req(remote=remote)) is False


@pytest.mark.parametrize("marker", ["CF-Ray", "X-Navig-Via"])
def test_relayed_traffic_stays_remote_even_with_loopback_claims(marker) -> None:
    """Unchanged, and pinned here because the new rule must not reorder it away."""
    req = _Req(headers={marker: "x", "X-Forwarded-For": "127.0.0.1"}, remote="127.0.0.1")
    assert _request_is_local(req) is False


def test_a_repeated_header_is_read_in_full() -> None:
    """aiohttp keeps both lines of a header sent twice; the second one counts too."""
    from multidict import CIMultiDict

    headers = CIMultiDict([("X-Forwarded-For", "127.0.0.1"), ("X-Forwarded-For", "203.0.113.9")])
    assert _request_is_local(_Req(headers=headers, remote="127.0.0.1")) is False
