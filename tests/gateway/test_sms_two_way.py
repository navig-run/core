"""Two-way SMS: an allowed, Twilio-signed text is answered by the assistant.

Pins the three conditions that keep a phone number from becoming a remote shell:
the sender must be on ``sms.allowed_numbers``, the request must carry a valid Twilio
signature (whatever ``sms.verify_signature`` says), and the assistant is reached with
``allow_cli=False``. Also pins the Lighthouse fix: a relayed request is verified
against the edge URL Twilio actually signed, not the loopback URL it arrived on.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from navig.gateway.routes import sms_webhook

TOKEN = "twilio-test-token"
OWNER = "+15550100100"
EDGE = "https://edge.example.workers.dev"
DECK_KEY = "deck-key-for-tests-0123456789"


def _sign(url: str, params: dict[str, str]) -> str:
    data = url + "".join(k + params[k] for k in sorted(params))
    return base64.b64encode(hmac.new(TOKEN.encode(), data.encode(), hashlib.sha1).digest()).decode()


class _CM:
    def __init__(self, values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)

    get_live = get

    def refresh_global_config(self):
        pass


class _Secret:
    def __init__(self, v):
        self.v = v

    def reveal(self):
        return self.v


class _Vault:
    def get_secret(self, label):
        return _Secret(TOKEN if label == "twilio_auth_token" else "")


class _Adapter:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, thread_id, text, attachments=None):
        self.sent.append((thread_id, text))
        return type("R", (), {"ok": True, "error": None})()

    async def receive_webhook(self, form):
        return form

    async def ingest_event(self, event):
        pass


class _Registry:
    def __init__(self, adapter):
        self.adapter = adapter

    def get(self, name):
        return self.adapter if name == "sms" else None

    def get_unchecked(self, name):
        return self.get(name)


class _Router:
    def __init__(self):
        self.calls: list[dict] = []

    async def route_message(self, **kw):
        self.calls.append(kw)
        return "Disk C: is 41% full."


@pytest.fixture
def env(monkeypatch):
    state = {
        "config": {"sms.allowed_numbers": f"{OWNER}, +15550100999"},
        "adapter": _Adapter(),
        "router": _Router(),
        "notified": [],
        "spawned": [],
    }
    monkeypatch.setattr("navig.config.get_config_manager", lambda: _CM(state["config"]))
    monkeypatch.setattr("navig.vault.get_vault", lambda: _Vault())
    monkeypatch.setattr(
        "navig.messaging.adapter_registry.get_adapter_registry", lambda: _Registry(state["adapter"])
    )

    async def fake_dispatch(*a, **kw):
        state["notified"].append(a)

    monkeypatch.setattr("navig.notify.dispatch", fake_dispatch)
    monkeypatch.setattr("navig.core.background.spawn", lambda coro, name=None: state["spawned"].append(coro))
    monkeypatch.setattr(sms_webhook, "_seen_sids", type(sms_webhook._seen_sids)())
    return state


async def _post(env, form, *, sign_url=None, headers=None, bad_sig=False):
    gateway = type("G", (), {"router": env["router"]})()
    app = web.Application()
    sms_webhook.register(app, gateway)
    async with TestClient(TestServer(app)) as client:
        url = sign_url or f"http://{client.server.host}:{client.server.port}/sms/webhook"
        h = dict(headers or {})
        h["X-Twilio-Signature"] = "forged" if bad_sig else _sign(url, form)
        resp = await client.post("/sms/webhook", data=form, headers=h)
        assert resp.status == 200
        assert "<Response></Response>" in await resp.text()
    spawned, env["spawned"] = env["spawned"], []
    for coro in spawned:
        await coro
    return env


async def test_allowed_signed_text_is_answered_by_sms(env):
    await _post(env, {"From": OWNER, "Body": "how full is my disk?"})

    call = env["router"].calls[0]
    assert call["channel"] == "sms" and call["user_id"] == OWNER
    assert call["message"] == "how full is my disk?"
    assert call["allow_cli"] is False
    assert env["adapter"].sent == [(OWNER, "Disk C: is 41% full.")]
    assert env["notified"] == []  # the operator is talking to NAVIG, not being notified


async def test_formatting_differences_in_the_allowlist_still_match(env):
    env["config"]["sms.allowed_numbers"] = ["+1 (555) 010-0100"]
    await _post(env, {"From": OWNER, "Body": "hi"})
    assert len(env["router"].calls) == 1


async def test_unknown_number_only_notifies(env):
    await _post(env, {"From": "+15550199999", "Body": "navig vault list"})

    assert env["router"].calls == [] and env["adapter"].sent == []
    assert len(env["notified"]) == 1


async def test_allowed_number_without_a_valid_signature_is_not_answered(env):
    await _post(env, {"From": OWNER, "Body": "navig run whoami"}, bad_sig=True)

    assert env["router"].calls == [] and env["adapter"].sent == []
    assert len(env["notified"]) == 1  # still lands in the inbox (verify_signature is off)


async def test_empty_allowlist_answers_nobody(env):
    env["config"].pop("sms.allowed_numbers")
    await _post(env, {"From": OWNER, "Body": "hi"})
    assert env["router"].calls == []


async def test_lighthouse_relay_is_verified_against_the_edge_url(env):
    from navig.cloud.uplink import api_key_hash

    env["config"].update({"cloud.lighthouse_url": EDGE, "deck.api_key": DECK_KEY})
    edge_url = f"{EDGE}/sms/{api_key_hash(DECK_KEY)}"

    await _post(
        env, {"From": OWNER, "Body": "status"}, sign_url=edge_url, headers={"X-Navig-Via": "lighthouse"}
    )

    assert len(env["router"].calls) == 1


async def test_signature_for_the_loopback_url_fails_when_relayed(env):
    env["config"].update({"cloud.lighthouse_url": EDGE, "deck.api_key": DECK_KEY})

    # Signed for the loopback URL (what the old code rebuilt) — not what Twilio signs.
    await _post(env, {"From": OWNER, "Body": "status"}, headers={"X-Navig-Via": "lighthouse"})

    assert env["router"].calls == []


async def test_a_long_answer_is_capped_at_three_billed_segments(env):
    """The cap was three 1500-character SENDS — Twilio bills each as ~10 GSM-7
    segments, so a "three-segment" reply cost ~30. It is now three SEGMENTS."""
    async def long_reply(**kw):
        return "x" * 10_000

    env["router"].route_message = long_reply
    await _post(env, {"From": OWNER, "Body": "tell me everything"})

    assert len(env["adapter"].sent) == 1
    text = env["adapter"].sent[0][1]
    assert len(text) <= 3 * 153, "three concatenated GSM-7 segments"
    assert text.endswith("(full answer on the deck)")


def test_a_unicode_answer_is_budgeted_in_ucs2_segments():
    # Cyrillic forces UCS-2: 67 characters per concatenated segment.
    chunks = sms_webhook._reply_chunks("привет " * 1000)
    assert len(chunks) == 1
    assert len(chunks[0].encode("utf-16-le")) // 2 <= 3 * 67
    assert chunks[0].endswith("(full answer on the deck)")


def test_gsm7_extension_characters_cost_two_septets():
    chunks = sms_webhook._reply_chunks("{}" * 1000)
    assert sms_webhook._sms_units(chunks[0], True) <= 3 * 153


def test_a_short_answer_is_sent_untouched():
    assert sms_webhook._reply_chunks("  all good  ") == ["all good"]
    assert sms_webhook._reply_chunks("ok " * 150) == [("ok " * 150).strip()]  # 449 <= 459


async def test_a_failed_turn_still_answers(env):
    async def boom(**kw):
        raise RuntimeError("provider down")

    env["router"].route_message = boom
    await _post(env, {"From": OWNER, "Body": "hi"})

    assert len(env["adapter"].sent) == 1 and "couldn't" in env["adapter"].sent[0][1]


async def test_a_retried_message_is_answered_once(env):
    form = {"From": OWNER, "Body": "how full is my disk?", "MessageSid": "SM0001"}
    await _post(env, form)
    await _post(env, form)  # Twilio's retry, or a captured request replayed

    assert len(env["router"].calls) == 1
    assert env["adapter"].sent == [(OWNER, "Disk C: is 41% full.")]


async def test_a_replayed_unknown_sender_text_notifies_once(env):
    form = {"From": "+15550199999", "Body": "hello", "MessageSid": "SM0002"}
    await _post(env, form)
    await _post(env, form)
    assert len(env["notified"]) == 1


async def test_two_texts_with_different_ids_are_both_answered(env):
    await _post(env, {"From": OWNER, "Body": "one", "MessageSid": "SM0003"})
    await _post(env, {"From": OWNER, "Body": "two", "MessageSid": "SM0004"})
    assert [c["message"] for c in env["router"].calls] == ["one", "two"]


def test_old_ids_expire_and_the_memory_stays_bounded(monkeypatch):
    monkeypatch.setattr(sms_webhook, "_seen_sids", type(sms_webhook._seen_sids)())
    assert sms_webhook._already_seen({"MessageSid": "SMa"}, now=0.0) is False
    assert sms_webhook._already_seen({"MessageSid": "SMa"}, now=10.0) is True
    assert sms_webhook._already_seen({"MessageSid": "SMa"}, now=sms_webhook._SEEN_TTL_S + 20) is False
    for i in range(sms_webhook._SEEN_MAX + 50):
        sms_webhook._already_seen({"MessageSid": f"SM{i}"}, now=100.0)
    assert len(sms_webhook._seen_sids) <= sms_webhook._SEEN_MAX
    assert sms_webhook._already_seen({}, now=0.0) is False  # no id → never deduped


def test_a_retry_of_the_oldest_cached_id_is_still_recognised(monkeypatch):
    monkeypatch.setattr(sms_webhook, "_seen_sids", type(sms_webhook._seen_sids)())
    for i in range(sms_webhook._SEEN_MAX):
        sms_webhook._already_seen({"MessageSid": f"SM{i}"}, now=1.0)
    assert sms_webhook._already_seen({"MessageSid": "SM0"}, now=2.0) is True


def test_an_unsigned_delivery_never_suppresses_the_signed_one(monkeypatch):
    monkeypatch.setattr(sms_webhook, "_seen_sids", type(sms_webhook._seen_sids)())
    form = {"MessageSid": "SMx"}
    assert sms_webhook._already_seen(form, now=1.0, authentic=False) is False
    assert sms_webhook._already_seen(form, now=2.0) is False
    assert sms_webhook._already_seen(form, now=3.0) is True
    assert sms_webhook._already_seen(form, now=4.0, authentic=False) is True


async def test_a_number_revoked_after_the_first_read_is_no_longer_answered(env, monkeypatch):
    """`get` is the daemon's process-lifetime snapshot; the allowlist must be read live
    so `navig config set sms.allowed_numbers` revokes a number without a restart."""

    class _StaleCM(_CM):
        def __init__(self, stale, live):
            super().__init__(stale)
            self.live = live

        def get_live(self, key, default=None):
            return self.live.get(key, default)

    live = {"sms.allowed_numbers": OWNER}
    cm = _StaleCM({"sms.allowed_numbers": OWNER}, live)
    monkeypatch.setattr("navig.config.get_config_manager", lambda: cm)
    assert OWNER in sms_webhook._allowed_numbers()

    live["sms.allowed_numbers"] = "+15550100999"  # the operator revoked OWNER
    assert OWNER not in sms_webhook._allowed_numbers()
    await _post(env, {"From": OWNER, "Body": "hi"})
    assert env["router"].calls == []


@pytest.fixture
def notify_store(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", False)
    return store


async def test_a_redelivered_text_is_answered_once(env, notify_store):
    form = {"From": OWNER, "Body": "how full is my disk?", "MessageSid": "SM0123456789abcdef"}
    await _post(env, form)
    await _post(env, form)  # Twilio retry, or a replay of the captured signed request

    assert len(env["router"].calls) == 1
    assert env["adapter"].sent == [(OWNER, "Disk C: is 41% full.")]


async def test_a_text_whose_reply_failed_is_released_for_the_retry(env, notify_store):
    class _Down(_Adapter):
        async def send_message(self, thread_id, text, attachments=None):
            return type("R", (), {"ok": False, "error": "down"})()

    env["adapter"] = _Down()
    form = {"From": OWNER, "Body": "hi", "SmsSid": "SMfeedface"}
    await _post(env, form)
    await _post(env, form)

    assert len(env["router"].calls) == 2
