"""Every file that can put a message in Telegram is classified, and every button answers.

A message nobody asked for must follow the operator's switches (master, the type's
Telegram cell, pause, digest…). That is only true of senders that go through
``navig.notify``; a new file calling the Bot API directly would bypass all of them and
nothing would fail. So a file with a send call must be listed here:

* ``GATED``     — proactive; sends only through ``navig.notify`` (checked below).
* ``REQUIRED``  — an action is waiting for the operator's yes: never silenced by a mute.
* ``REPLY``     — answers a command, a tap or a customer's message, or shows its progress.
* ``EXTERNAL``  — publishes somewhere else for the operator (a channel post, a mail).
* ``TRANSPORT`` — the layer the others call.
* ``EXPLICIT``  — the operator asked for exactly this message (a command, a reminder they set).
* ``SEPARATE``  — runs without NAVIG's store, so there is no switch to read.
"""

from __future__ import annotations

import ast
import re
from functools import lru_cache
from pathlib import Path

import pytest

_CORE = Path(__file__).resolve().parents[2]
_REPO = _CORE.parent
_CH = "core/navig/gateway/channels/"
_TG = "core/navig/telegram/"

_SEND = re.compile(
    r"""["']send(?:Message|Photo|Video|Document|MediaGroup|RichMessage|Audio|Voice|Animation)["']"""
    r"""|/send(?:Message|Photo|Video|Document|Audio|Voice)\b"""
    r"""|\bnotify_operator\(|\bsend_card\(|\.send_message\("""
)
_THROUGH_NOTIFY = re.compile(
    r"""\bpublish(?:_sync)?\(|\bdispatch\(|telegram_wanted\(|\bkind=|["']kind["']"""
)

GATED = {
    "core/navig/checkins/engine.py",
    "core/navig/commands/body.py",
    "core/navig/commands/habit.py",
    "core/navig/gateway/notifications.py",
    "core/navig/notify/document.py",
    _TG + "deletions.py",
    _TG + "user_deletions.py",
    "plugins/navig-cabinet/navig_cabinet/_core.py",
    "plugins/navig-cabinet/navig_cabinet/paperwork/commands/paperwork.py",
    "plugins/navig-email/navig_email/notify_compat.py",
    "plugins/navig-perplexity/navig_perplexity/telegram.py",
    "plugins/navig-tasks/navig_tasks/telegram_cards.py",
}
REQUIRED = {
    "core/navig/approval/handlers.py",
    "core/navig/tools/telegram_approval_backend.py",
}
REPLY = {
    _CH + "nl_settings_intents.py",
    _CH + "task_card.py",
    _CH + "telegram_autoheal.py",
    _CH + "telegram_checklist.py",
    _CH + "telegram_commands.py",
    _CH + "telegram_courrier.py",
    _CH + "telegram_forum.py",
    _CH + "telegram_keyboards.py",
    _CH + "telegram_mesh.py",
    _CH + "telegram_messengers_mixin.py",
    _CH + "telegram_navigator.py",
    _CH + "telegram_progress.py",
    _CH + "telegram_reactions.py",
    _CH + "telegram_refiner.py",
    _CH + "telegram_renderer.py",
    _CH + "telegram_voice.py",
    _CH + "utils/decorators.py",
    _TG + "agenda_actions.py",
    _TG + "appointments.py",
    _TG + "autoreply.py",
    _TG + "biz_agenda.py",
    _TG + "biz_card.py",
    _TG + "biz_commands.py",
    _TG + "biz_todo.py",
    _TG + "body_actions.py",
    _TG + "business.py",
    _TG + "channel_capture.py",
    _TG + "engine_actions.py",
    _TG + "habit_actions.py",
    _TG + "music_actions.py",
    _TG + "os_access_actions.py",
    _TG + "prompt_actions.py",
    _TG + "read_actions.py",
    _TG + "reminders_view.py",
    _TG + "reply_actions.py",
    _TG + "telegram_triage.py",
    _TG + "tiktok_actions.py",
    "core/navig/agent/tools/chat_media_tools.py",
    "core/navig/gateway/reply_chunking.py",
    "core/navig/gateway/routes/sms_webhook.py",
    "core/navig/prompts/delivery.py",
    "plugins/navig-calendar/navig_calendar/tg.py",
    "plugins/navig-display/navig_display/telegram.py",
    "plugins/navig-distribution/navig_distribution/tg_command.py",
    "plugins/navig-email/navig_email/tg.py",
    "plugins/navig-email/navig_email/tg_command.py",
    "plugins/navig-social/navig_social/card_runner.py",
}
EXTERNAL = {
    "core/navig/agent/proactive/imap_email.py",
    "core/navig/comms/dispatch.py",
    "core/navig/gateway/deck/routes/telegram_manager.py",
    "core/navig/gateway/matrix_notifier.py",
    "core/navig/messaging/send.py",
    "plugins/navig-companion/navig_companion/share.py",
    "plugins/navig-distribution/navig_distribution/broadcast/compose.py",
    "plugins/navig-distribution/navig_distribution/broadcast/contract.py",
    "plugins/navig-distribution/navig_distribution/broadcast/staging.py",
    "plugins/navig-distribution/navig_distribution/broadcast/transport.py",
    "plugins/navig-distribution/navig_distribution/telegram_outreach.py",
    "plugins/navig-distribution/navig_distribution/telegram_sync.py",
    "plugins/navig-email/navig_email/imap.py",
    "plugins/navig-matrix/navig_matrix/commands/matrix.py",
    "plugins/navig-social/navig_social/social/dispatcher.py",
    "plugins/navig-social/navig_social/social/publishers.py",
}
TRANSPORT = {
    _CH + "discord.py",
    _CH + "matrix.py",
    _CH + "telegram.py",
    _CH + "telegram_messaging_mixin.py",
    _TG + "api.py",
    _TG + "card_transport.py",
    _TG + "cards.py",
    "core/navig/integrations/comms_router.py",
    "core/navig/integrations/telegram_bridge.py",
    "core/navig/messaging/adapters/telegram_adapter.py",
    "core/navig/messaging/notify_operator.py",
    "core/navig/notify/router.py",
    "core/navig/notify/telegram_routes.py",
    "plugins/navig-social/navig_social/social/approval_card.py",
}
# biz_reminders: a reminder the operator set, sent in the chat they set it for.
# notice_cards: opened by a tap or by the greeting jobs, which gate it themselves.
EXPLICIT = {
    _TG + "biz_reminders.py",
    _TG + "notice_cards.py",
    "plugins/navig-distribution/navig_distribution/telegram_cards.py",
    "plugins/navig-home/navig_home/speech.py",
}
# navig-mini is a stand-alone agent copied to a bare server.
SEPARATE = {
    "plugins/navig-mini/agent.py",
    "plugins/navig-mini/install.py",
    "plugins/navig-mini/monitor.py",
}
CLASSES = {
    "GATED": GATED, "REQUIRED": REQUIRED, "REPLY": REPLY, "EXTERNAL": EXTERNAL,
    "TRANSPORT": TRANSPORT, "EXPLICIT": EXPLICIT, "SEPARATE": SEPARATE,
}


@lru_cache(maxsize=1)
def _sources() -> dict[str, str]:
    """Shipped Python of core and the plugins, by repo-relative path."""
    out: dict[str, str] = {}
    roots = [_CORE / "navig", *sorted((_REPO / "plugins").glob("navig-*"))]
    for root in roots:
        for path in root.rglob("*.py"):
            rel = path.relative_to(_REPO).as_posix()
            if any(part in {"tests", "build", "node_modules", "__pycache__", ".venv", "dist"}
                   for part in path.parts):
                continue
            out[rel] = path.read_text(encoding="utf-8", errors="replace")
    return out


def _code(text: str) -> str:
    """*text* without comment lines, so prose about sending is not a sender."""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


@lru_cache(maxsize=1)
def _senders() -> set[str]:
    return {rel for rel, text in _sources().items() if _SEND.search(_code(text))}


def _has_plugins() -> bool:
    return any(rel.startswith("plugins/") for rel in _sources())


def test_the_scan_sees_the_tree() -> None:
    assert len(_sources()) > 800
    assert len(_senders()) > 50


def test_every_telegram_sender_is_classified() -> None:
    known = set().union(*CLASSES.values())
    missing = sorted(_senders() - known)
    assert not missing, (
        "These files send to Telegram and are not classified. If the message is one "
        "nobody asked for, send it through navig.notify (publish/dispatch) and add the "
        "file to GATED; otherwise add it to the class that is true:\n  " + "\n  ".join(missing)
    )


def test_no_classified_file_is_gone_or_listed_twice() -> None:
    listed = [rel for files in CLASSES.values() for rel in files]
    assert len(listed) == len(set(listed))
    senders = _senders()
    stale = sorted(
        rel for rel in listed
        if rel not in senders and (rel.startswith("core/") or _has_plugins())
    )
    assert not stale, f"listed but no longer sending: {stale}"


def test_gated_senders_go_through_the_notification_layer() -> None:
    sources = _sources()
    direct = [rel for rel in sorted(GATED & set(sources)) if not _THROUGH_NOTIFY.search(sources[rel])]
    assert not direct, f"GATED but never calls navig.notify: {direct}"


def _literal_types() -> dict[str, set[str]]:
    """Type keys written as literals in calls into ``navig.notify``."""
    found: dict[str, set[str]] = {}
    for rel, text in _sources().items():
        if "navig.notify" not in text and "notify_operator" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            value: ast.expr | None = None
            if name in {"publish", "publish_sync", "dispatch", "notify_dispatch", "telegram_wanted"}:
                value = node.args[0] if node.args and isinstance(node.func, ast.Name) else None
            elif name == "notify_operator":
                value = next((k.value for k in node.keywords if k.arg == "kind"), None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.setdefault(value.value, set()).add(rel)
    return found


def test_every_type_a_producer_names_is_registered() -> None:
    """An unregistered type is recorded in the Feed only, so the message silently
    never reaches the phone and has no row to switch it on."""
    from navig.notify.types import TYPE_KEYS

    found = _literal_types()
    assert len(found) > 15
    unknown = {
        key: sorted(files) for key, files in found.items()
        if key not in TYPE_KEYS and not key.startswith("signal:")
    }
    assert not unknown, f"unregistered notification types: {unknown}"


def _constants(rel: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for node in ast.parse(_sources()[rel]).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name) and isinstance(node.value.value, str):
                    out[target.id] = node.value.value
    return out


def _card_prefixes() -> tuple[dict[str, set[str]], set[str]]:
    """``(prefix → files drawing cards with it, registered prefixes)``."""
    used: dict[str, set[str]] = {}
    registered: set[str] = set()
    for rel, text in _sources().items():
        for literal in re.findall(r"""["']cd:([a-z]+):""", _code(text)):
            used.setdefault(literal, set()).add(rel)
        if "Context(" not in text and "register_card_action(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name not in {"Context", "register_card_action"}:
                continue
            arg, value = node.args[0], None
            if isinstance(arg, ast.Constant):
                value = arg.value
            elif isinstance(arg, ast.Name):
                value = _constants(rel).get(arg.id)
            elif isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                for sibling in _sources():
                    if sibling.endswith(f"/{arg.value.id}.py") and sibling.split("/")[1] == rel.split("/")[1]:
                        value = _constants(sibling).get(arg.attr) or value
            if not isinstance(value, str):
                continue
            if name == "register_card_action":
                registered.add(value)
            elif "cards" in text:
                used.setdefault(value, set()).add(rel)
    return used, registered


def test_every_card_button_has_a_handler() -> None:
    """A card whose prefix nobody registered shows buttons that do nothing."""
    if not _has_plugins():
        pytest.skip("plugins are not in this checkout")
    used, registered = _card_prefixes()
    assert len(registered) >= 8 and len(used) >= 6
    dead = {p: sorted(files) for p, files in used.items() if p not in registered}
    assert not dead, f"card prefixes with no handler: {dead}"
