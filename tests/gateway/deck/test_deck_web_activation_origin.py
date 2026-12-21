"""navig.run/activate may paste a license into the local daemon — and nothing else.

The deck's loopback bypass trusts no website Origin, so the activation page got 401
on every paste. The exception is exactly one Origin family, one method and one path,
on a genuinely local request; everything else a website sends is still refused.
"""

import pytest

from navig.gateway.deck.auth import _DEV_BYPASS_SENTINEL, _get_user_id, configure_deck_auth

PASTE = "/api/deck/license/paste"


class _Req:
    """Minimal aiohttp.web.Request stand-in: headers, remote, method, path, mapping."""

    def __init__(
        self,
        origin: str,
        *,
        method: str = "POST",
        path: str = PASTE,
        remote: str = "127.0.0.1",
        extra: dict | None = None,
    ):
        self.headers = {"Origin": origin, **(extra or {})}
        self.remote = remote
        self.method = method
        self.path = path
        self.query: dict = {}
        self._store: dict = {}

    def __setitem__(self, key, value):
        self._store[key] = value

    def __getitem__(self, key):
        return self._store[key]

    def get(self, key, default=None):
        return self._store.get(key, default)


@pytest.fixture(params=[False, True], ids=["open", "telegram_only"])
def deck(request):
    configure_deck_auth(
        bot_token="123456:test-bot-token",
        allowed_users=[],
        require_auth=True,
        dev_mode=False,
        auth_max_age=3600,
        api_key="navig_" + "k" * 40,
        telegram_only=request.param,
    )


@pytest.mark.parametrize("origin", ["https://navig.run", "https://www.navig.run"])
def test_activation_page_may_paste(deck, origin):
    assert _get_user_id(_Req(origin)) == _DEV_BYPASS_SENTINEL


@pytest.mark.parametrize(
    "req",
    [
        _Req("https://navig.run", path="/api/deck/license/raw", method="GET"),
        _Req("https://navig.run", path="/api/deck/license/status", method="GET"),
        _Req("https://navig.run", path="/api/deck/vault/list", method="GET"),
        _Req("https://navig.run", path=PASTE + "/", method="POST"),
        _Req("https://navig.run", method="GET"),
        _Req("http://navig.run"),
        _Req("https://navig.run.evil.example"),
        _Req("https://evil.example"),
        _Req("null"),
        # Tunneled / relayed traffic never counts as local, whatever its Origin.
        _Req("https://navig.run", extra={"CF-Ray": "abc"}),
        _Req("https://navig.run", extra={"X-Navig-Via": "lighthouse"}),
        _Req("https://navig.run", remote="203.0.113.9"),
    ],
    ids=[
        "raw-token",
        "status",
        "other-route",
        "trailing-slash",
        "get-paste",
        "plain-http",
        "lookalike-host",
        "other-site",
        "null-origin",
        "cf-tunnel",
        "relay",
        "remote-ip",
    ],
)
def test_everything_else_is_still_refused(deck, req):
    assert _get_user_id(req) is None
