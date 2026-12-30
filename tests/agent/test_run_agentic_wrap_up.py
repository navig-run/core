"""Regression: a run that stops early must not pass a half-sentence off as an answer.

On 2026-12-06 the Master-mission standing goal on the brain filed this as a
SUCCEEDED cycle report:

    Good, company space exists. Let me check for revenue/product information there:

That is the preamble a model sends *alongside* a tool call. The model repeated a
tool call it had already made, the duplicate guard broke the loop, and the
preamble became ``final_response`` with no incomplete flag — so the mission
executor filed it as a success and the next cycle read it back as memory.

Pinned here:
- the duplicate exit sets ``last_run_incomplete = "duplicate_loop"``;
- an unattended caller (``finalize_on_exhaustion=True``) gets ONE no-tools
  wrap-up call that turns the gathered evidence into the answer;
- an empty wrap-up keeps the run incomplete;
- chat callers (the default) keep today's behaviour: no extra call.
"""

import json
from types import SimpleNamespace

import pytest

MESSAGE = "check the company revenue"
PREAMBLE = "Good, company space exists. Let me check for revenue/product information there:"


def _fake_llm_config():
    return SimpleNamespace(
        provider="anthropic", model="claude-sonnet-5",
        temperature=0.2, max_tokens=512, base_url=None,
    )


class _Registry:
    def __init__(self):
        self.dispatched = []

    def get_openai_schemas(self, toolsets):
        return [{
            "function": {
                "name": "read_space",
                "description": "read a space",
                "parameters": {"type": "object", "properties": {}},
            }
        }]

    def available_names(self, toolsets):
        return ["read_space"]

    def dispatch(self, name, args, vault_injector=None):
        self.dispatched.append((name, args))
        return "company-space: 12 reports, revenue snapshot 2026-12-06"

    def get_entry(self, name):
        """The real browser tool's declarations; the scripted tools declare nothing."""
        from navig.agent.tools.browser_tools import BrowserTool

        return SimpleNamespace(tool_ref=BrowserTool()) if name == BrowserTool.name else None


class _ScriptedClient:
    """Serves one scripted response per ``complete()`` call and records requests."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return self._responses.pop(0)


def _tool_turn(content=PREAMBLE):
    from navig.providers.clients import CompletionResponse, ToolCall

    return CompletionResponse(
        content=content,
        tool_calls=[ToolCall(id="call_1", name="read_space", arguments=json.dumps({"space": "company"}))],
        usage={"prompt_tokens": 1, "completion_tokens": 1},
    )


def _text(content):
    from navig.providers.clients import CompletionResponse

    return CompletionResponse(content=content, usage={"prompt_tokens": 1, "completion_tokens": 1})


def _install(monkeypatch, client):
    registry = _Registry()
    monkeypatch.setattr("navig.agent.tools.register_all_tools", lambda: None)
    monkeypatch.setattr("navig.agent.agent_tool_registry._AGENT_REGISTRY", registry)
    monkeypatch.setattr("navig.llm.router.suggest_toolsets", lambda user_input: [])
    monkeypatch.setattr("navig.llm.router.resolve_llm", lambda mode="coding": _fake_llm_config())
    monkeypatch.setattr("navig.providers.get_builtin_provider", lambda name: object())
    monkeypatch.setattr(
        "navig.providers.create_client",
        lambda provider_cfg, api_key=None, timeout=120.0, **kw: client,
    )
    return registry


@pytest.mark.asyncio
async def test_a_repeated_tool_call_is_flagged_incomplete_in_chat_and_costs_no_extra_call(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_tool_turn(), _tool_turn()])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE)

    assert agent.last_run_incomplete == "duplicate_loop"
    assert reply == PREAMBLE, "chat callers still see the text they saw before"
    assert len(client.requests) == 2, "the default (chat) path must not add a wrap-up call"


@pytest.mark.asyncio
async def test_an_unattended_run_gets_one_wrap_up_call_and_its_answer(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    report = "**Found** revenue snapshot 2026-12-06.\nSTATUS: CONTINUE"
    client = _ScriptedClient([_tool_turn(), _tool_turn(), _text(report)])
    registry = _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert reply == report
    assert agent.last_run_incomplete is None, "a real wrap-up answer is a complete run"
    assert registry.dispatched, "the evidence the wrap-up summarises was really gathered"
    wrap_up = client.requests[-1]
    assert wrap_up.tools is None, "the wrap-up call must not offer tools"
    assert any(
        getattr(m, "role", None) == "tool" for m in wrap_up.messages
    ), "the wrap-up must see the tool results it is asked to summarise"


@pytest.mark.asyncio
async def test_an_empty_wrap_up_leaves_the_run_incomplete(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_tool_turn(), _tool_turn(), _text("")])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert agent.last_run_incomplete == "duplicate_loop"
    assert reply == PREAMBLE


@pytest.mark.asyncio
async def test_a_wrap_up_that_calls_a_tool_again_is_not_an_answer(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_tool_turn(), _tool_turn(), _tool_turn("still checking")])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert agent.last_run_incomplete == "duplicate_loop"


@pytest.mark.asyncio
async def test_a_normal_answer_never_triggers_the_wrap_up(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_tool_turn(), _text("All checked. STATUS: CONTINUE")])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert reply == "All checked. STATUS: CONTINUE"
    assert agent.last_run_incomplete is None
    assert len(client.requests) == 2


# ── an EMPTY reply mid-run (2026-12-13: 14 turns of reading, nothing on the 15th) ──


@pytest.mark.asyncio
async def test_an_empty_reply_after_tool_work_gets_the_wrap_up_when_unattended(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    report = "**Found** revenue snapshot 2026-12-06.\nSTATUS: CONTINUE"
    client = _ScriptedClient([_tool_turn(), _text(""), _text(report)])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert reply == report
    assert agent.last_run_incomplete is None
    wrap_up = client.requests[-1]
    assert wrap_up.tools is None
    roles = [getattr(m, "role", None) for m in wrap_up.messages]
    assert roles[-1] == "user" and roles[-2] == "tool", (
        "the empty assistant turn must not be sent back: a provider refuses a "
        f"conversation with an empty text block. Roles: {roles}"
    )


@pytest.mark.asyncio
async def test_an_empty_reply_with_an_empty_wrap_up_is_still_an_honest_failure(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_tool_turn(), _text(""), _text("")])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert agent.last_run_incomplete == "empty_response"
    assert "empty response" in reply


@pytest.mark.asyncio
async def test_an_empty_reply_in_chat_costs_no_extra_call(monkeypatch):
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_tool_turn(), _text("")])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    await agent.run_agentic(message=MESSAGE)

    assert agent.last_run_incomplete == "empty_response"
    assert len(client.requests) == 2


def test_the_wrap_up_notice_does_not_pose_as_the_operator() -> None:
    """A live report told the operator THEY had stopped the tools; the repeat guard had."""
    from navig.agent.conv.agent import ConversationalAgent

    assert "not a message from the operator" in ConversationalAgent._WRAP_UP_PROMPT


def _look_turn():
    from navig.providers.clients import CompletionResponse, ToolCall

    return CompletionResponse(
        content="",
        tool_calls=[ToolCall(id="call_1", name="browser_tool", arguments=json.dumps({"action": "snapshot"}))],
        usage={"prompt_tokens": 1, "completion_tokens": 1},
    )


@pytest.mark.asyncio
async def test_looking_at_a_page_again_is_not_a_loop(monkeypatch):
    """Live: a goal re-read a page and its cycle was ended after 6 turns."""
    from navig.agent.conv import ConversationalAgent

    client = _ScriptedClient([_look_turn(), _look_turn(), _look_turn(), _text("Three events found.")])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    reply = await agent.run_agentic(message=MESSAGE, finalize_on_exhaustion=True)

    assert reply == "Three events found."
    assert agent.last_run_incomplete is None


@pytest.mark.asyncio
async def test_a_browser_call_repeated_without_end_still_stops(monkeypatch):
    from navig.agent.conv import ConversationalAgent
    from navig.agent.tools.browser_tools import BrowserTool

    client = _ScriptedClient([_look_turn() for _ in range(20)])
    _install(monkeypatch, client)

    agent = ConversationalAgent()
    await agent.run_agentic(message=MESSAGE)

    assert agent.last_run_incomplete == "duplicate_loop"
    assert len(client.requests) == BrowserTool.repeats_allowed + 2
