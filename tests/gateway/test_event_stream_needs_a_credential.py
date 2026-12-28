"""`GET /api/events` takes the deck's access rule instead of having none.

Measured 2026-12-20: the stream is registered outside `/api/deck` (a browser EventSource
cannot send the headers the deck middleware reads), and its only check ran when
`deck.telegram_only` was on. In the default posture any machine that could reach the port
subscribed to every system event with no credential. Under the lock, any Telegram user
with valid initData was accepted: the allowlist the REST surface applies was skipped.

The rule now matches the REST surface: this machine's own client, the deck key, a
brain-link device token, or initData from an allowed user. A browser passes the key or
the initData in the query string.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest

from navig.gateway.deck.auth import authorize_event_stream, configure_deck_auth

BOT_TOKEN = "123456:test-bot-token"
API_KEY = "navig_" + "k" * 40
LAN_PEER = "192.168.1.50"


def _init_data(user_id: int = 555) -> str:
    auth_date = str(int(time.time()))
    user_json = json.dumps({"id": user_id, "first_name": "T"}, separators=(",", ":"))
    fields = {"auth_date": auth_date, "user": user_json}
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({"auth_date": auth_date, "user": user_json, "hash": digest})


class _Req:
    def __init__(self, *, remote: str = LAN_PEER, headers: dict | None = None,
                 query: dict | None = None):
        self.headers = headers or {}
        self.remote = remote
        self.query = query or {}
        self.path = "/api/events"
        self.method = "GET"
        self._store: dict = {}

    def __setitem__(self, key, value):
        self._store[key] = value

    def __getitem__(self, key):
        return self._store[key]

    def get(self, key, default=None):
        return self._store.get(key, default)


def _configure(*, telegram_only: bool = False, allowed: list[int] | None = None,
               dev_mode: bool = False) -> None:
    configure_deck_auth(
        bot_token=BOT_TOKEN,
        allowed_users=allowed or [],
        require_auth=True,
        dev_mode=dev_mode,
        auth_max_age=3600,
        api_key=API_KEY,
        telegram_only=telegram_only,
    )


# ── the default posture: no telegram lock ────────────────────────────────────


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {},
        {"headers": {"X-Forwarded-For": "127.0.0.1"}},
        {"query": {"key": "navig_wrong"}},
        {"query": {"key": ""}},
        {"query": {"key": "ключ"}},
        {"headers": {"Authorization": "Bearer navig_wrong"}},
        {"query": {"init_data": "auth_date=1&user=%7B%7D&hash=00"}},
        {"remote": "127.0.0.1", "headers": {"Origin": "https://evil.example"}},
        {"remote": "127.0.0.1", "headers": {"X-Navig-Via": "lighthouse"}},
        {"remote": "127.0.0.1", "headers": {"CF-Ray": "8a1b2c"}},
    ],
)
def test_a_caller_without_a_credential_is_refused(request_kwargs) -> None:
    _configure()
    assert authorize_event_stream(_Req(**request_kwargs)) is not None


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"query": {"key": API_KEY}},
        {"headers": {"Authorization": f"Bearer {API_KEY}"}},
        # Callables: signed when the test runs. Signed at collection, they were older than
        # auth_max_age by the time a long suite reached them.
        lambda: {"query": {"init_data": _init_data()}},
        lambda: {"headers": {"X-Telegram-Init-Data": _init_data()}},
        {"remote": "127.0.0.1"},
        {"remote": "127.0.0.1", "headers": {"Origin": "http://localhost:7432"}},
    ],
)
def test_a_caller_with_a_deck_credential_gets_the_stream(request_kwargs) -> None:
    _configure()
    if callable(request_kwargs):
        request_kwargs = request_kwargs()
    assert authorize_event_stream(_Req(**request_kwargs)) is None


def test_a_local_page_keeps_its_stream_in_dev_mode() -> None:
    """dev_mode exercises per-user REST auth; it never closed the local event stream."""
    _configure(dev_mode=True)
    assert authorize_event_stream(_Req(remote="127.0.0.1")) is None
    assert authorize_event_stream(_Req()) is not None


def test_the_allowlist_applies_to_a_telegram_user_on_the_stream() -> None:
    _configure(allowed=[777])
    refusal = authorize_event_stream(_Req(query={"init_data": _init_data(555)}))
    assert refusal == "user 555 not in allowed_users"
    assert authorize_event_stream(_Req(query={"init_data": _init_data(777)})) is None
    # The deck key is the operator, not a Telegram user: no allowlist applies to it.
    assert authorize_event_stream(_Req(query={"key": API_KEY})) is None


# ── locked to the Telegram Mini App ──────────────────────────────────────────


def test_the_lock_retires_the_key_on_the_stream_as_it_does_on_rest() -> None:
    _configure(telegram_only=True)
    assert authorize_event_stream(_Req(query={"key": API_KEY})) is not None
    assert authorize_event_stream(_Req(headers={"Authorization": f"Bearer {API_KEY}"})) is not None
    assert authorize_event_stream(_Req(query={"init_data": _init_data()})) is None
    assert authorize_event_stream(_Req(remote="127.0.0.1")) is None


def test_the_lock_no_longer_admits_every_telegram_user() -> None:
    """Valid initData proves a Telegram account, not that it is the operator's."""
    _configure(telegram_only=True, allowed=[777])
    assert authorize_event_stream(_Req(query={"init_data": _init_data(555)})) is not None
    assert authorize_event_stream(_Req(query={"init_data": _init_data(777)})) is None


def test_the_refusal_names_the_reason_for_the_log() -> None:
    _configure()
    assert authorize_event_stream(_Req()) == "no credential presented"
    stale = _Req(query={"init_data": "auth_date=1&user=%7B%7D&hash=00"})
    assert "initData" in authorize_event_stream(stale)
