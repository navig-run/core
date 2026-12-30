"""An approval request must actually reach the operator, with buttons that resolve it.

Measured on the operator's install: 55 `approval_expired` incidents, every one
`channel="mission"`, `user_id="system"`, all auto-DENIED on a 120 s timeout. Nothing
unsafe ran (dangerous commands hard-deny regardless of policy) — but autonomous
remediation could never run, because nobody was ever asked.

`TelegramApprovalHandler` existed the whole time and was unreachable FOUR ways:

  1. never instantiated anywhere in the tree;
  2. early-returned unless `request.channel == "telegram"` — but the requests that
     need a human come from the MISSION channel;
  3. imported `telegram` (python-telegram-bot), which is not a dependency here, so
     the import raised into a broad `except` that logged and moved on;
  4. sent `reply_markup=<PTB object>` while this channel takes
     `keyboard: list[list[dict]]`.

The RESPONSE half was already wired — `create_telegram_channel` passes
`on_approval_response`, and the keyboard dispatcher routes a tap into
`manager.respond()`. But the gateway's own `_init_channels` built the channel
WITHOUT that argument, so on the live channel a tap answered "Approval system
unavailable". Two construction sites, one wired.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from navig.approval.handlers import TelegramApprovalHandler


class _Level:
    def __init__(self, value: str) -> None:
        self.value = value


@dataclass
class _Req:
    id: str = "req-123"
    command: str = "Remediate health issues"
    channel: str = "mission"
    user_id: str = "system"          # exactly what the live incidents carry
    level: Any = field(default_factory=lambda: _Level("confirm"))
    expires_at: Any = None
    description: str = ""


class _Manager:
    def __init__(self) -> None:
        self.registered = []

    def on_request(self, cb) -> None:
        self.registered.append(cb)


class _Builder:
    """Stands in for the channel's ResponseKeyboardBuilder."""

    def __init__(self) -> None:
        self.made = []

    def _make_button(self, text, action, msg_hash, extra=None, **kw):
        self.made.append((action, extra))
        return {"text": text, "callback_data": f"{action}:{msg_hash}"}


class _Channel:
    """The native channel: `keyboard=`, not PTB's `reply_markup=`."""

    def __init__(self) -> None:
        self._kb_builder = _Builder()
        self.sent = []

    async def send_message(self, chat_id, text, parse_mode=None, keyboard=None, **kw):
        self.sent.append(
            {"chat_id": chat_id, "text": text, "keyboard": keyboard, "parse_mode": parse_mode}
        )
        return {"message_id": 1}


def test_constructing_the_handler_registers_it() -> None:
    """Building it IS the wiring — the constructor subscribes to the manager."""
    m = _Manager()
    TelegramApprovalHandler(m, bot=_Channel(), owner_chat_id=900000001)
    assert m.registered, "the handler did not subscribe to approval requests"


async def test_a_mission_approval_is_sent_with_resolvable_buttons() -> None:
    """THE regression: channel='mission', user_id='system' — the real shape."""
    ch = _Channel()
    h = TelegramApprovalHandler(_Manager(), bot=ch, owner_chat_id=900000001)

    await h.on_approval_request(_Req())

    assert ch.sent, (
        "a mission approval sent nothing — this is the state in which 55 requests "
        "expired unanswered"
    )
    msg = ch.sent[0]
    assert msg["chat_id"] == 900000001, "user_id='system' must fall back to the owner"
    assert "Remediate health issues" in msg["text"]
    kb = msg["keyboard"]
    assert kb and len(kb[0]) == 2, "an approval with no buttons cannot be answered"
    actions = [a for a, _ in ch._kb_builder.made]
    assert actions == ["approve", "cancel"], (
        "the buttons must use the actions the EXISTING dispatcher understands "
        f"(approve/cancel), got {actions}"
    )
    for _, extra in ch._kb_builder.made:
        assert extra and extra.get("request_id") == "req-123", (
            "the request id must ride in `extra` — the dispatcher reads it from "
            "there, and a hand-rolled callback_data arrives with no entry at all"
        )


async def test_a_cli_approval_is_not_pushed_to_telegram() -> None:
    """CLI answers in the terminal it was typed in; pushing it too is noise."""
    ch = _Channel()
    h = TelegramApprovalHandler(_Manager(), bot=ch, owner_chat_id=1)
    await h.on_approval_request(_Req(channel="cli"))
    assert ch.sent == []


async def test_a_numeric_user_id_wins_over_the_owner() -> None:
    ch = _Channel()
    h = TelegramApprovalHandler(_Manager(), bot=ch, owner_chat_id=999)
    await h.on_approval_request(_Req(user_id="4242"))
    assert ch.sent[0]["chat_id"] == 4242


async def test_no_destination_sends_nothing_rather_than_crashing() -> None:
    """int('system') raises — the old code would have died here."""
    ch = _Channel()
    h = TelegramApprovalHandler(_Manager(), bot=ch, owner_chat_id=None)
    await h.on_approval_request(_Req())
    assert ch.sent == []


def test_the_handler_does_not_depend_on_python_telegram_bot() -> None:
    """`telegram` is not a dependency here; importing it swallowed the whole send.

    Checked on the AST, not the text: the docstrings in this file and in the handler
    both MENTION `reply_markup` and `from telegram import` while describing the old
    bug, so a substring scan fails on correct code. (It did — that is why this reads
    the tree.)
    """
    import ast
    import inspect

    from navig.approval import handlers

    tree = ast.parse(inspect.getsource(handlers.TelegramApprovalHandler))

    imported = {
        n.module
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module
    } | {
        alias.name for n in ast.walk(tree) if isinstance(n, ast.Import) for alias in n.names
    }
    assert not any(m == "telegram" or m.startswith("telegram.") for m in imported), (
        "python-telegram-bot is not installed; that import raised into the broad "
        f"except and silently disabled every approval prompt. imports={sorted(imported)}"
    )

    kwargs = {
        kw.arg
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        for kw in n.keywords
        if kw.arg
    }
    assert "reply_markup" not in kwargs, (
        "this channel takes keyboard=, not PTB's reply_markup="
    )
    assert "keyboard" in kwargs, (
        "anti-vacuity floor: no keyword named `keyboard` is passed anywhere, so the "
        "check above is comparing against a send that does not exist"
    )


async def test_the_prompt_shows_what_is_being_approved_not_just_the_tool_name() -> None:
    """Six prompts reading only `tool bash_exec` — the operator tapped Approve
    six times without knowing what would run. The description carries the tool
    AND its arguments; it must be on the card, HTML-escaped."""
    ch = _Channel()
    h = TelegramApprovalHandler(_Manager(), bot=ch, owner_chat_id=1)
    await h.on_approval_request(
        _Req(
            command="tool bash_exec",
            channel="telegram",
            user_id="1",
            description="Agent tool call: `bash_exec` (moderate) — command=navig doctor <all>",
        )
    )

    text = ch.sent[0]["text"]
    assert "navig doctor" in text, "the command text IS the decision"
    assert "&lt;all&gt;" in text, "HTML-escaped: a crafted argument must not become markup"


async def test_a_description_that_merely_repeats_the_command_adds_no_line() -> None:
    ch = _Channel()
    h = TelegramApprovalHandler(_Manager(), bot=ch, owner_chat_id=1)
    await h.on_approval_request(_Req(command="deploy prod", description="Execute: deploy prod"))

    assert "Execute:" not in ch.sent[0]["text"]


async def test_the_card_goes_out_tagged_for_the_system_sweep() -> None:
    """telegram.system_cleanup only sweeps what was tagged at send time — an
    untagged approval card would sit in the chat forever (incident 2026-10-13:
    yesterday's cards were still there the next morning)."""
    from navig.telegram import chat_tidy

    seen: dict[str, object] = {}

    class _Tagged(_Channel):
        async def send_message(self, chat_id, text, parse_mode=None, keyboard=None, **kw):
            seen["kind"] = chat_tidy._KIND.get()
            seen["routine"] = chat_tidy._ROUTINE.get()
            return await super().send_message(
                chat_id, text, parse_mode=parse_mode, keyboard=keyboard, **kw
            )

    token = chat_tidy._ROUTINE.set(False)
    kind_token = chat_tidy._KIND.set("notice")
    try:
        h = TelegramApprovalHandler(_Manager(), bot=_Tagged(), owner_chat_id=900000001)
        await h.on_approval_request(_Req())
    finally:
        chat_tidy._KIND.reset(kind_token)
        chat_tidy._ROUTINE.reset(token)

    assert seen == {"kind": "system", "routine": True}


async def test_the_sent_card_is_remembered_on_its_pending_request(tmp_path, monkeypatch) -> None:
    """The tidy keeps an approval card until its request is answered or expired —
    which needs the card's message id written next to the pending request."""
    import time

    from navig.approval import journal

    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    journal.record_pending("req-123", command="x", channel="mission", user_id="system",
                           level="CONFIRM", expires_at=time.time() + 900)
    h = TelegramApprovalHandler(_Manager(), bot=_Channel(), owner_chat_id=900000001)
    await h.on_approval_request(_Req())

    assert journal.pending_cards() == {(900000001, 1)}
    journal.clear_pending("req-123")
    assert journal.pending_cards() == set()


def _card(monkeypatch, lang: str = "en", **fields) -> str:
    from datetime import datetime

    from navig.approval.handlers import TelegramApprovalHandler
    from navig.core import i18n

    monkeypatch.setattr(i18n, "current_language", lambda: lang)
    base = {
        "command": "Tidy logs", "description": "", "channel": "mission",
        "level": SimpleNamespace(value="confirm"), "expires_at": datetime(2026, 1, 1, 14, 33, 33),
    }
    return TelegramApprovalHandler._card_text(SimpleNamespace(**{**base, **fields}))


def test_a_mission_prompt_renders_its_markdown(monkeypatch) -> None:
    text = _card(monkeypatch, description="**Logs**: run `navig logs` <now>")
    assert "<b>Logs</b>" in text and "<code>navig logs</code>" in text
    assert "**" not in text and "&lt;now&gt;" in text
    assert "14:33" in text


def test_a_tool_command_is_shown_verbatim(monkeypatch) -> None:
    """Reading a command as Markdown would hide the very characters that matter."""
    text = _card(monkeypatch, channel="gateway", command="bash_exec", description="rm *.log *.tmp __x__")
    assert "rm *.log *.tmp __x__" in text


def test_the_prompt_follows_the_operators_language(monkeypatch) -> None:
    text = _card(monkeypatch, lang="ru", level=SimpleNamespace(value="dangerous"))
    assert "Можно это сделать?" in text and "Approval" not in text
    assert "approval.card" not in text, "a missing locale key reached the chat"
