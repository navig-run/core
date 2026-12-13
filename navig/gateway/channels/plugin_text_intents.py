"""Natural-language messages a capability plugin owns — the ``telegram:message`` hook.

Core's free-text chain (settings intents, prompt/reminder sniffs, then the command
registry) is closed: a plugin could put a button on its own Telegram message
(``navig.telegram.plugin_callbacks``) but had no way to answer a phrase it owns. So a
capability that works perfectly through the CLI and the agent still cost a model turn
from chat — or was never reached at all, because the fuzzy resolver only knows core's
commands.

A plugin fills that gap from its ``register()``::

    from navig.core.hooks import register_hook
    register_hook("telegram:message", my_handler)

The handler receives ``event.context`` with ``channel``, ``chat_id``, ``user_id``,
``text``, ``is_group`` and ``metadata``. If the message is its own, it sends the reply
through ``channel`` and sets ``event.cancel = True``. Doing neither means "not mine"
and the message continues down the normal chain — that contract is what keeps a plugin
from ever swallowing chat it does not own.

This runs **after** the open-prompt handlers (a reply to a prompt still belongs to the
prompt) and **before** both the fuzzy command resolver and any model call. Short
phrases are included on purpose: the resolver below skips 1-2 word messages, yet a
device command is often exactly that ("dim", "brighter").
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

_EVENT_KEY = "telegram:message"


async def try_handle_plugin_text_intents(
    channel: Any,
    *,
    text: str,
    chat_id: Any,
    user_id: Any,
    metadata: dict[str, Any] | None = None,
    is_group: bool = False,
) -> bool:
    """Offer a bare message to registered plugin handlers; True when one answered.

    Fail-open by design: an unreadable hook bus or a handler that raises must leave the
    message to the normal chain rather than drop it on the floor.
    """
    stripped = (text or "").strip()
    if not stripped or stripped.startswith("/"):
        return False
    try:
        from navig.core.hooks import get_registered_hooks, trigger_hook
    except Exception as exc:  # noqa: BLE001 — an old/partial core simply has no plugins
        logger.debug("plugin text intents unavailable: %s", exc)
        return False
    if _EVENT_KEY not in get_registered_hooks():
        return False
    try:
        event = await trigger_hook(
            "telegram",
            "message",
            context={
                "channel": channel,
                "chat_id": chat_id,
                "user_id": user_id,
                "text": stripped,
                "is_group": bool(is_group),
                "metadata": metadata or {},
            },
        )
    except Exception as exc:  # noqa: BLE001 — a hook bug must never block the chat
        logger.debug("telegram:message hooks skipped: %s", exc)
        return False
    return bool(getattr(event, "cancel", False))
