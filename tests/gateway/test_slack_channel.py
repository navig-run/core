"""Slack Socket Mode channel: acks every envelope, answers only allowed users, never runs the CLI."""

from __future__ import annotations

import asyncio
import json

from aiohttp import web
from aiohttp.test_utils import TestServer

from navig.gateway.channels import slack

OWNER = "U0OWNER"


def _env(event, envelope_id="E1"):
    return {"type": "events_api", "envelope_id": envelope_id, "payload": {"event": event}}


def _dm(text="how full is my disk?", user=OWNER, ts="1.1", **extra):
    return {"type": "message", "channel_type": "im", "channel": "D1", "user": user, "text": text, "ts": ts, **extra}


class _Recorder:
    def __init__(self, reply="Disk C: is 41% full."):
        self.calls = []
        self.reply = reply

    async def __call__(self, channel, user_id, text, meta, **kw):
        self.calls.append({"channel": channel, "user": user_id, "text": text, "meta": meta, **kw})
        return self.reply


def _channel(handler=None):
    ch = slack.SlackChannel("xoxb-test", "xapp-test", frozenset({OWNER}), handler)
    ch.posted = []

    async def post(channel, text, thread):
        ch.posted.append((channel, text, thread))
        return True

    ch._post = post
    return ch


async def _drain():
    for _ in range(5):
        await asyncio.sleep(0)


async def _handle(ch, envelope):
    acks = []

    async def send(msg):
        acks.append(msg)

    result = await ch.handle_envelope(envelope, send)
    await _drain()
    return result, acks


async def test_an_allowed_dm_is_acked_and_answered_without_the_cli():
    rec = _Recorder()
    ch = _channel(rec)
    result, acks = await _handle(ch, _env(_dm()))
    assert result == "answering" and acks == [{"envelope_id": "E1"}]
    assert rec.calls[0]["allow_cli"] is False and rec.calls[0]["channel"] == "slack"
    assert ch.posted == [("D1", "Disk C: is 41% full.", "1.1")]


async def test_a_mention_is_answered_in_its_thread_with_the_mention_stripped():
    rec = _Recorder()
    ch = _channel(rec)
    event = {"type": "app_mention", "channel": "C1", "user": OWNER, "text": "<@UBOT> status?", "ts": "2.2", "thread_ts": "2.0"}
    await _handle(ch, _env(event))
    assert rec.calls[0]["text"] == "status?"
    assert ch.posted == [("C1", "Disk C: is 41% full.", "2.0")]


async def test_only_the_apps_own_mention_is_stripped():
    rec = _Recorder()
    ch = _channel(rec)
    mention = {"type": "app_mention", "channel": "C1", "user": OWNER}
    named = _env({**mention, "text": "<@UBOT> send it to <@UALICE>", "ts": "1.0"})
    await _handle(ch, named)  # no authorizations: only the opening mention is ours
    named = _env({**mention, "text": "<@UALICE> asked, <@UBOT> answer <@UALICE>", "ts": "2.0"})
    named["payload"]["authorizations"] = [{"user_id": "UBOT", "is_bot": True}]
    await _handle(ch, named)
    await _handle(ch, _env(_dm("<@UALICE> needs the report", ts="3.0")))
    assert [c["text"] for c in rec.calls] == [
        "send it to <@UALICE>",
        "<@UALICE> asked, answer <@UALICE>",
        "<@UALICE> needs the report",
    ]


async def test_a_channel_thread_never_shares_a_session_with_the_dm_or_another_thread():
    from types import SimpleNamespace

    from navig.gateway.channel_router import ChannelRouter
    from navig.gateway.session_manager import NavigSessionKey

    rec = _Recorder()
    ch = _channel(rec)
    mention = {"type": "app_mention", "channel": "C1", "user": OWNER, "text": "<@UBOT> hi", "ts": "2.0"}
    await _handle(ch, _env(_dm()))
    await _handle(ch, _env(mention))
    await _handle(ch, _env({**mention, "ts": "2.5", "thread_ts": "2.0"}))
    await _handle(ch, _env({**mention, "ts": "3.0"}))

    keys = []

    async def _handle_message(*, session_key, **_):
        keys.append(session_key)
        return "ok"

    async def _emit(*_a, **_kw):
        return None

    router = object.__new__(ChannelRouter)
    router.gateway = SimpleNamespace(
        config=SimpleNamespace(default_agent="default"),
        event_queue=SimpleNamespace(emit=_emit),
        system_events=SimpleNamespace(emit=_emit),
    )
    router._get_bindings = list
    router._record_engagement_interaction = lambda *_: None
    router._handle_message = _handle_message
    for call in rec.calls:
        await router.route_message("slack", call["user"], call["text"], call["meta"], allow_cli=False)
    dm, thread, reply, other = keys
    assert dm == NavigSessionKey.for_dm(agent_id="default", channel="slack", user_id=OWNER)
    assert thread == reply
    assert len({dm, thread, other}) == 3


async def test_a_stranger_is_acked_but_never_reaches_the_agent():
    rec = _Recorder()
    ch = _channel(rec)
    result, acks = await _handle(ch, _env(_dm("navig vault list", user="U0STRANGER")))
    assert result == "refused" and acks and rec.calls == [] and ch.posted == []


async def test_bot_messages_edits_and_channel_chatter_are_ignored():
    rec = _Recorder()
    ch = _channel(rec)
    for event in (_dm(bot_id="B1"), _dm(subtype="message_changed"),
                  {"type": "message", "channel_type": "channel", "user": OWNER, "text": "hi", "ts": "3"}):
        assert (await _handle(ch, _env(event)))[0] == "ignored"
    assert rec.calls == []


async def test_a_retried_envelope_is_answered_once():
    rec = _Recorder()
    ch = _channel(rec)
    await _handle(ch, _env(_dm(client_msg_id="m1"), "E1"))
    result, acks = await _handle(ch, _env(_dm(client_msg_id="m1"), "E2"))
    assert result == "duplicate" and acks == [{"envelope_id": "E2"}]
    assert len(rec.calls) == 1


async def test_disconnect_asks_for_a_reconnect():
    assert (await _handle(_channel(), {"type": "disconnect", "reason": "refresh_requested"}))[0] == "reconnect"


async def test_a_long_answer_is_capped():
    ch = _channel(_Recorder("x" * 50_000))
    await _handle(ch, _env(_dm()))
    assert len(ch.posted) == slack._MAX_PARTS
    assert ch.posted[-1][1].endswith("ask for the rest)")


def test_not_enabled_or_no_tokens_means_no_channel(monkeypatch):
    class _CM:
        def __init__(self, cfg):
            self.cfg = cfg

        def get(self, key, default=None):
            return self.cfg.get(key, default)

    monkeypatch.setattr("navig.config.get_config_manager", lambda: _CM({}))
    assert slack.create_slack_channel(None) is None

    def missing(ref):
        raise KeyError(ref)

    monkeypatch.setattr("navig.config.get_config_manager", lambda: _CM({"slack.enabled": "true"}))
    monkeypatch.setattr("navig.vault.federation_client.resolve", missing)
    assert slack.create_slack_channel(None) is None

    monkeypatch.setattr("navig.vault.federation_client.resolve", lambda ref: "tok")
    monkeypatch.setattr("navig.config.get_config_manager",
                        lambda: _CM({"slack.enabled": "true", "slack.allowed_users": "U1, U2"}))
    ch = slack.create_slack_channel(None)
    assert ch is not None and ch.allowed_users == frozenset({"U1", "U2"})


async def test_a_full_socket_mode_round_trip_against_a_fake_slack(monkeypatch):
    acks, posted = [], []
    done = asyncio.Event()

    async def open_conn(request):
        assert request.headers["Authorization"] == "Bearer xapp-test"
        return web.json_response({"ok": True, "url": str(server.make_url("/ws"))})

    async def ws(request):
        sock = web.WebSocketResponse()
        await sock.prepare(request)
        await sock.send_str(json.dumps({"type": "hello"}))
        await sock.send_str(json.dumps(_env(_dm(), "E9")))
        acks.append(json.loads((await sock.receive()).data))
        await done.wait()
        await sock.close()
        return sock

    async def post(request):
        assert request.headers["Authorization"] == "Bearer xoxb-test"
        posted.append(await request.json())
        done.set()
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_post("/api/apps.connections.open", open_conn)
    app.router.add_get("/ws", ws)
    app.router.add_post("/api/chat.postMessage", post)
    server = TestServer(app)
    await server.start_server()
    monkeypatch.setattr(slack, "_API", str(server.make_url("/api")))
    rec = _Recorder()
    ch = slack.SlackChannel("xoxb-test", "xapp-test", frozenset({OWNER}), rec)
    try:
        await ch.start()
        await asyncio.wait_for(done.wait(), 10)
    finally:
        await ch.stop()
        await server.close()
    assert acks == [{"envelope_id": "E9"}]
    assert posted == [{"channel": "D1", "text": "Disk C: is 41% full.", "thread_ts": "1.1"}]
    assert rec.calls[0]["allow_cli"] is False
