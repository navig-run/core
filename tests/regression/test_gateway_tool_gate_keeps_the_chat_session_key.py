"""A tool gate raised from a gateway chat must be approvable from that chat.

`ChannelRouter` builds `agent:<id>:telegram:default:dm:<user>` but called `agent.chat()`
without it, and `chat()` called `run_agentic()` without it, so the gate was filed under
the agent instance's random id as channel `agent`. The Telegram responder answers only
channel `telegram` requests for the tapping user, so the operator could not approve.
Three links, each tested: router -> chat, chat -> run_agentic, key -> (channel, user).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from navig.gateway.channel_router import ChannelRouter
from navig.gateway.session_manager import NavigSessionKey
from navig.tools.approval import _split_session_key


class _RecordingAgent:
    def __init__(self) -> None:
        self.current_task = None
        self.on_status_update = None
        self._last_account_fallback = None
        self.chat_kwargs: dict = {}

    def set_user_identity(self, user_id="", username=""):
        pass

    def set_active_persona(self, persona="", soul_content=None, *, space="", cwd=None):
        pass

    def set_language_preferences(self, detected_language="", last_detected_language=""):
        pass

    async def chat(self, message, tier_override="", *, on_partial=None, effort="", session_key=""):
        self.chat_kwargs = {"session_key": session_key}
        return "ok"


async def test_the_router_hands_its_session_key_to_the_agent(monkeypatch):
    gateway = SimpleNamespace(
        config_manager=SimpleNamespace(global_config={}),
        config=SimpleNamespace(default_agent="default"),
        run_agent_turn=AsyncMock(return_value="fallback"),
    )
    router = ChannelRouter(gateway)
    agent = _RecordingAgent()
    monkeypatch.setattr(router, "_get_conversational_agent", lambda _key: agent)
    monkeypatch.setattr(router, "_check_quick_commands", AsyncMock(return_value=None))
    key = NavigSessionKey.for_dm(agent_id="default", channel="telegram", user_id="42")

    assert await router._handle_message(
        agent_id="default", session_key=key, message="hi", metadata={"user_id": 42}
    ) == "ok"
    assert agent.chat_kwargs["session_key"] == key


async def test_chat_forwards_the_session_key_to_run_agentic():
    from navig.agent.conv.agent import ConversationalAgent

    agent = object.__new__(ConversationalAgent)
    agent._agentic_tools_registered = True
    seen: dict = {}

    async def _run_agentic(message, **kwargs):
        seen.update(kwargs)
        return "done"

    agent.run_agentic = _run_agentic

    assert await agent.chat("hi", session_key="agent:default:telegram:default:dm:42") == "done"
    assert seen["session_key"] == "agent:default:telegram:default:dm:42"


def test_a_gateway_session_key_names_its_channel_and_user():
    dm = NavigSessionKey.for_dm(agent_id="default", channel="telegram", user_id="42")
    assert _split_session_key({"session_key": dm})[:2] == ("telegram", "42")
    hosted = NavigSessionKey.for_host_context(base_key=dm, host_name="web1")
    assert _split_session_key({"session_key": hosted})[:2] == ("telegram", "42")
    assert _split_session_key({"session_key": f"{dm}:incognito"})[:2] == ("telegram", "42")


def test_other_session_keys_keep_their_meaning():
    assert _split_session_key({"session_key": "telegram:user:12345"})[:2] == (
        "telegram",
        "user:12345",
    )
    assert _split_session_key({"session_key": "abc123"})[:2] == ("agent", "abc123")
    assert _split_session_key({}) == ("agent", "local", "agent:local")
    assert _split_session_key({"session_key": "agent:default:main"})[0] == "agent"
