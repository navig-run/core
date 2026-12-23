"""Deck telegram_only lockdown — remote access is initData-only; local survives.

When deck.telegram_only is on, valid Telegram initData is the ONLY *remote*
credential: the api_key Bearer and the dev_mode header are disabled, and
tunneled traffic (CF-Ray / forwarded headers — beyond the caller's control)
gets no user id (→ 401). Genuinely-local requests keep the desktop bypass —
the desktop OS app proxies to its own daemon over plain loopback, and
`navig miniapp deploy` sets this flag, so an absolute lock would cut the
operator's own desktop off. With the flag off, the existing bypasses work.
"""

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

from navig.gateway.deck import auth as deck_auth
from navig.gateway.deck.auth import _DEV_BYPASS_SENTINEL, _get_user_id, configure_deck_auth

BOT_TOKEN = "123456:test-bot-token"
API_KEY = "navig_" + "k" * 40


def _make_init_data(user_id: int = 555, auth_date: int | None = None) -> str:
    """Build a valid Telegram WebApp initData query string for BOT_TOKEN."""
    auth_date = auth_date or int(time.time())
    user_json = json.dumps({"id": user_id, "first_name": "T"}, separators=(",", ":"))
    fields = {"auth_date": str(auth_date), "user": user_json}
    data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode({"auth_date": str(auth_date), "user": user_json, "hash": h})


class _Req:
    """Minimal stand-in for aiohttp.web.Request (what _get_user_id reads/writes).

    aiohttp's Request is a MutableMapping — the deck code stashes request-scoped
    values on it (`request["deck_user_id"]`, and now `request["_deck_auth_reason"]`
    so the middleware can name a rejection). Model that mapping so the fake stays
    a faithful stand-in.
    """

    def __init__(self, headers: dict | None = None, remote: str = "127.0.0.1", query: dict | None = None):
        self.headers = headers or {}
        self.remote = remote
        self.query = query or {}
        self._store: dict = {}

    def __setitem__(self, key, value):
        self._store[key] = value

    def __getitem__(self, key):
        return self._store[key]

    def get(self, key, default=None):
        return self._store.get(key, default)


def _configure(telegram_only: bool) -> None:
    configure_deck_auth(
        bot_token=BOT_TOKEN,
        allowed_users=[],
        require_auth=True,
        dev_mode=False,
        auth_max_age=3600,
        api_key=API_KEY,
        telegram_only=telegram_only,
    )


def test_locked_accepts_valid_initdata():
    _configure(telegram_only=True)
    req = _Req(headers={"X-Telegram-Init-Data": _make_init_data(user_id=555)})
    assert _get_user_id(req) == 555


def test_locked_keeps_local_desktop_bypass():
    """The desktop OS talks to its own daemon over plain loopback — locking the
    public deck must not lock the operator's own desktop out."""
    _configure(telegram_only=True)
    assert _get_user_id(_Req(headers={}, remote="127.0.0.1")) == _DEV_BYPASS_SENTINEL
    # Local dev server / extension origins stay allowed…
    ok = _Req(headers={"Origin": "http://localhost:7432"}, remote="127.0.0.1")
    assert _get_user_id(ok) == _DEV_BYPASS_SENTINEL
    # …but a hostile website's fetch to 127.0.0.1 carries its own origin → 401.
    evil = _Req(headers={"Origin": "https://evil.example"}, remote="127.0.0.1")
    assert _get_user_id(evil) is None


def test_locked_rejects_tunneled_traffic_masquerading_as_local():
    """Uplink/tunnel traffic reaches the daemon FROM 127.0.0.1 but always carries
    edge headers the caller cannot strip — it must never claim the local bypass."""
    _configure(telegram_only=True)
    cf = _Req(headers={"CF-Ray": "8f2-IAD", "CF-Connecting-IP": "203.0.113.9"}, remote="127.0.0.1")
    assert _get_user_id(cf) is None
    fwd = _Req(headers={"X-Forwarded-For": "203.0.113.9"}, remote="127.0.0.1")
    assert _get_user_id(fwd) is None


def test_locked_rejects_bearer_api_key():
    # Bearer is a remote-browser credential; under the lock it stays disabled
    # (a REMOTE request presenting it gets nothing).
    _configure(telegram_only=True)
    req = _Req(headers={"Authorization": f"Bearer {API_KEY}", "CF-Ray": "8f2-IAD"}, remote="127.0.0.1")
    assert _get_user_id(req) is None


def test_locked_rejects_bad_initdata():
    # Real TMA traffic arrives via the tunnel (CF-Ray present) — forged/expired
    # initData authenticates nothing and there is no fallback for remote callers.
    _configure(telegram_only=True)
    req = _Req(
        headers={
            "X-Telegram-Init-Data": "auth_date=1&user=%7B%22id%22%3A1%7D&hash=deadbeef",
            "CF-Ray": "8f2-IAD",
        }
    )
    assert _get_user_id(req) is None


def test_unlocked_still_bypasses_loopback_and_bearer():
    _configure(telegram_only=False)
    assert _get_user_id(_Req(headers={}, remote="127.0.0.1")) == _DEV_BYPASS_SENTINEL
    assert _get_user_id(_Req(headers={"Authorization": f"Bearer {API_KEY}"})) == _DEV_BYPASS_SENTINEL


def test_accessors_reflect_config():
    _configure(telegram_only=True)
    assert deck_auth.deck_telegram_only() is True
    assert deck_auth.deck_bot_token() == BOT_TOKEN
    _configure(telegram_only=False)
    assert deck_auth.deck_telegram_only() is False


def test_string_config_booleans_are_coerced():
    """`navig config set` stores raw STRINGS, and bool("false") is True — so a
    deck.telegram_only / deck.dev_mode the operator disabled would silently stay ON.
    configure_deck_auth must coerce these (both gate security behaviour)."""
    # telegram_only: "false" must turn the remote lockdown OFF, not read truthy.
    _configure(telegram_only="false")
    assert deck_auth.deck_telegram_only() is False
    _configure(telegram_only="true")
    assert deck_auth.deck_telegram_only() is True
    _configure(telegram_only="off")
    assert deck_auth.deck_telegram_only() is False

    # dev_mode: the local-bypass gate — same footgun, stored as a real bool.
    def _cfg_dev(dev_mode):
        configure_deck_auth(
            bot_token=BOT_TOKEN, allowed_users=[], require_auth=True,
            dev_mode=dev_mode, auth_max_age=3600, api_key=API_KEY, telegram_only=False,
        )

    _cfg_dev("false")
    assert deck_auth._deck_config["dev_mode"] is False
    _cfg_dev("on")
    assert deck_auth._deck_config["dev_mode"] is True
    _cfg_dev(True)  # real bools still pass through unchanged
    assert deck_auth._deck_config["dev_mode"] is True


def test_spoofed_forwarded_header_from_a_lan_peer_is_not_local():
    """A non-loopback peer that writes `X-Forwarded-For: 127.0.0.1` (and omits Origin /
    CF-Ray) used to count as local — granting the deck bypass and every `_local_only`
    route. Forwarded headers only count when the direct peer is itself loopback."""
    from navig.gateway.deck.auth import is_local_request

    _configure(telegram_only=False)
    spoof = _Req(headers={"X-Forwarded-For": "127.0.0.1"}, remote="192.168.1.5")
    assert is_local_request(spoof) is False
    assert _get_user_id(spoof) is None
    assert is_local_request(_Req(headers={}, remote="192.168.1.5")) is False
    # A genuine local proxy relaying a local client is still local.
    assert is_local_request(_Req(headers={"X-Forwarded-For": "127.0.0.1"}, remote="127.0.0.1"))


def test_appended_forwarded_hop_from_a_local_proxy_is_not_local():
    """nginx's `$proxy_add_x_forwarded_for` APPENDS the real client: a remote caller
    that sends `X-Forwarded-For: 127.0.0.1` arrives as "127.0.0.1, <real ip>" from a
    loopback peer. Trusting the first hop let it past the telegram_only lock."""
    from navig.gateway.deck.auth import is_local_request

    _configure(telegram_only=True)
    req = _Req(headers={"X-Forwarded-For": "127.0.0.1, 203.0.113.5"}, remote="127.0.0.1")
    assert is_local_request(req) is False
    assert _get_user_id(req) is None
    ok = _Req(headers={"X-Forwarded-For": "127.0.0.1, ::1"}, remote="127.0.0.1")
    assert is_local_request(ok) is True


def test_unlocked_initdata_identity_wins_over_the_routing_bearer():
    """The Mini App sends initData AND the Bearer (the edge routes on the Bearer). With
    the Bearer checked first every Mini App user became the bypass user: no allowlist,
    and per-user settings read/written under the wrong id."""
    _configure(telegram_only=False)
    both = _Req(
        headers={
            "X-Telegram-Init-Data": _make_init_data(user_id=555),
            "Authorization": f"Bearer {API_KEY}",
        }
    )
    assert _get_user_id(both) == 555
    # A bad initData does not lock out a valid Bearer.
    bad = _Req(
        headers={
            "X-Telegram-Init-Data": "auth_date=1&user=%7B%22id%22%3A1%7D&hash=deadbeef",
            "Authorization": f"Bearer {API_KEY}",
            "CF-Ray": "8f2-IAD",
        }
    )
    assert _get_user_id(bad) == _DEV_BYPASS_SENTINEL
