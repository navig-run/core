"""
Telegram Reaction Intelligence
================================
Translates Telegram ``message_reaction`` updates into semantic signals:

  👍  positive feedback  → memory taxonomy (FEEDBACK)
  👎  negative feedback  → trigger /refine on the original query
  🔥  bookmark          → save bot reply to wiki inbox
  🤔  explain more      → AI elaborates on the bot reply
  💯  pin               → pin the message in group chats

Module-level constants are the single source of truth for all emoji→action
mappings.  Only emojis from the Telegram-approved reaction set are used here.
⭐ and 🔁 are NOT in Telegram's allowed reaction set and must never be added.

⚠ NOT WIRED. Both integration points below were removed when reactions stopped being
an action trigger — ``_process_update`` now does ``if update.get("message_reaction"):
return`` with the comment "replaced by reply keywords (see navig.telegram.reply_actions)".
Nothing in ``core/navig`` calls into this module, so none of the mappings above happen.

The header used to assert those calls as fact, which is how a reader concludes the
feature works: a docstring describing a caller is a CLAIM about another file, and this
one outlived the caller it described. Kept (rather than deleted) because the emoji→action
mapping is the reference for whatever replaces it, and because deleting a subsystem is a
product decision, not a cleanup. Listed in
``tests/quality/test_no_unreachable_channel_handlers.py::KNOWN_UNWIRED``.

Former integration points, for whoever revives it:
- ``TelegramChannel._process_update`` would call ``self._on_message_reaction(upd)``
- ``TelegramChannel._send_response`` would call ``self._record_bot_reply(…)`` after
  every AI response so the ring buffer can resolve reactions to their queries.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from navig.core.coerce import coerce_bool

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


def _t(key: str, **fields: object) -> str:
    """Operator-facing text in the install's language (lazy import keeps startup light)."""
    from navig.core import i18n  # noqa: PLC0415

    return i18n.t(key, **fields)

# ---------------------------------------------------------------------------
# Dispatch table — emoji → bound-method name (single source of truth)
# ---------------------------------------------------------------------------
# All entries MUST be verified Telegram reaction emojis.
# See: https://core.telegram.org/bots/api#reactiontypeemoji
_REACTION_DISPATCH: dict[str, str] = {
    "👍": "_reaction_positive_feedback",
    "👎": "_reaction_request_refine",
    "🔥": "_reaction_bookmark_wiki",
    "🤔": "_reaction_explain_more",
    "💯": "_reaction_pin_message",
}

# AI-action reactions are a SEPARATE concern from the canned-ack reactions above:
# each runs a sandboxed, no-tools LLM text op (navig.telegram.ai_actions) gated by the
# owner's per-tool policy. They build their own reply, so they need no _REACTION_ACKS
# entry — keeping the canned table closed + ack-paired. emoji→tool is config-remappable
# (telegram.business.emoji.<emoji>); this table is just which emojis route to the handler.
_AI_REACTION_DISPATCH: dict[str, str] = {
    "🌍": "_reaction_ai_action",
    "🌐": "_reaction_ai_action",
    "📋": "_reaction_ai_action",
    "💡": "_reaction_ai_action",
}

# TikTok-action reactions — analyse a shared TikTok link (description + top
# comments → AI briefing) via navig.telegram.tiktok_actions. Gated by the owner's
# 'download' policy. Separate table so each reaction concern stays independent.
_TIKTOK_REACTION_DISPATCH: dict[str, str] = {
    "🎵": "_reaction_tiktok",
    "🎬": "_reaction_tiktok",
    "📹": "_reaction_tiktok",
}

# Ack reactions sent back on the same message after a handler runs.
# Empty string means the ack is a chat message instead (see per-handler).
_REACTION_ACKS: dict[str, str] = {
    "👍": "🫡",
    "👎": "✍️",
    "🔥": "✅",
    "🤔": "🤔",
    "💯": "📌",
}

# Guard: only dispatch on added reactions, not removals
_MIN_NEW_REACTION_COUNT: int = 1


class TelegramReactionsMixin:
    """Mixin — translate incoming ``message_reaction`` events into actions.

    Must be mixed into ``TelegramChannel`` which already provides:
    - ``self._api_call(method, data)``
    - ``self.send_message(chat_id, text, …)``
    - ``self._is_user_authorized(user_id, chat_id, is_group)``
    - ``self._is_group_chat_id(chat_id)``
    - ``self._keep_typing(chat_id)``
    - ``self._send_response(chat_id, response, original_text, user_id, …)``
    - ``self.on_message`` callable
    """

    # ------------------------------------------------------------------
    # Public entry point — called by _process_update
    # ------------------------------------------------------------------

    async def _on_message_reaction(self, reaction_update: dict) -> None:
        """Dispatch a ``message_reaction`` event to the appropriate handler."""
        cfg = self._get_reactions_config()
        if not coerce_bool(cfg.get("reactions_enabled", True), default=True):
            return

        new_reactions: list[dict] = reaction_update.get("new_reaction") or []
        if len(new_reactions) < _MIN_NEW_REACTION_COUNT:
            return  # user removed a reaction — nothing to do

        chat: dict = reaction_update.get("chat") or {}
        chat_id: int = int(chat.get("id") or 0)
        if not chat_id:
            return

        msg_id: int = int(reaction_update.get("message_id") or 0)
        if not msg_id:
            return

        user_info: dict = reaction_update.get("user") or {}
        user_id: int = int(user_info.get("id") or 0)

        # Auth check — only configured users (the owner) may trigger reaction actions.
        # NARROW EXCEPTION: a sandboxed AI tool (translate/summarize/…) whose owner
        # policy is "both" may be triggered by anyone — it is a no-tools text op with
        # zero system access, so a counterparty running it grants no privilege. Every
        # other reaction stays strictly owner-only.
        is_group = chat.get("type") in ("group", "supergroup")
        is_owner = bool(user_id) and self._is_user_authorized(user_id, chat_id, is_group)
        if not is_owner:
            _first = next((r.get("emoji", "") for r in new_reactions if r.get("type") == "emoji"), "")
            _allow_both = False
            try:
                from navig.telegram import ai_actions as _tg_ai
                from navig.telegram import permissions as _tg_perm

                _tool = _tg_ai.emoji_to_tool(_first)
                _allow_both = bool(_tool and _tool in _tg_ai.LLM_TOOLS
                                   and _tg_perm.tool_policy(_tool) == "both")
                if not _allow_both:
                    # TikTok emoji → analyse: allowed for a counterparty only when
                    # the owner sets the 'download' policy to 'both'.
                    from navig.telegram import tiktok_actions as _tg_tt

                    _allow_both = bool(_first in _tg_tt.TIKTOK_REACTION_EMOJIS
                                       and _tg_perm.tool_policy("download") == "both")
            except Exception:  # noqa: BLE001
                _allow_both = False
            if not _allow_both:
                return

        # Dispatch on the first recognised emoji; ignore multiple per update.
        for rxn in new_reactions:
            if rxn.get("type") != "emoji":
                continue
            emoji: str = rxn.get("emoji", "")
            handler_name = (
                _REACTION_DISPATCH.get(emoji)
                or _AI_REACTION_DISPATCH.get(emoji)
                or _TIKTOK_REACTION_DISPATCH.get(emoji)
            )
            if handler_name:
                handler = getattr(self, handler_name, None)
                if handler:
                    try:
                        await handler(
                            chat_id=chat_id,
                            msg_id=msg_id,
                            user_id=user_id,
                            emoji=emoji,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Reaction handler %r failed for chat=%s msg=%s: %s",
                            handler_name,
                            chat_id,
                            msg_id,
                            exc,
                        )
            break  # only the first recognised emoji per update

    # ------------------------------------------------------------------
    # Individual handlers
    # ------------------------------------------------------------------

    async def _reaction_positive_feedback(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """👍 → save positive memory signal (FEEDBACK) and ack with 🫡."""
        try:
            from navig.memory.store import get_memory_store

            store = get_memory_store()
            store.add(
                content=f"User reacted 👍 to bot message {msg_id} in chat {chat_id}.",
                memory_type="FEEDBACK",
                metadata={"emoji": emoji, "msg_id": msg_id, "valence": "positive"},
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not save positive reaction to memory store: %s", exc)

    async def _reaction_ai_action(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """🌍/🌐/📋/💡 → run a SANDBOXED AI text action on the reacted message and reply.

        Security: uses navig.telegram.ai_actions (text-in → text-out LLM, zero tools /
        zero system access — prompt-injection in the message cannot escalate). Gated by
        the owner's per-tool policy; a non-owner only reaches here for a 'both' tool.
        """
        from navig.telegram import ai_actions

        tool = ai_actions.emoji_to_tool(emoji)
        if not tool or tool not in ai_actions.LLM_TOOLS:
            return
        is_owner = user_id in getattr(self, "allowed_users", set())
        # The reacted message's text comes from the catalog (reactions carry no body).
        text = ""
        try:
            from navig.store.telegram_catalog import TelegramCatalogStore

            row = TelegramCatalogStore().get_message_by_ref(chat_id, msg_id)
            text = (row or {}).get("text") or ""
        except Exception:  # noqa: BLE001
            text = ""
        if not text:
            return
        res = await ai_actions.run_text_action(tool, text, is_owner=is_owner)
        if not res.get("ok"):
            return
        label = {"translate": "🌍 Translation", "summarize": "📋 Summary",
                 "context": "🤔 Context", "explain": "💡 Explanation"}.get(tool, tool.title())
        # AI output is markdown → send as a RICH message (renders headings/lists/
        # quotes); send_rich_message falls back to plain HTML where unsupported.
        body = f"**{label}**\n\n{res['result']}"
        try:
            await self.send_rich_message(chat_id, markdown=body, reply_to_message_id=msg_id)
        except Exception:  # noqa: BLE001
            await self.send_message(chat_id, res["result"])

    async def _reaction_tiktok(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """🎵/🎬/📹 → analyse the TikTok link in the reacted message (owner/'both' gated).

        Delegates to navig.telegram.tiktok_actions, which re-extracts the URL from
        the cataloged message, fetches metadata + top comments, and posts an AI
        markdown briefing. The AI step is the same no-tools text call used elsewhere.
        """
        from navig.telegram import tiktok_actions

        # handle_reaction returns whether it actually briefed anything — it is
        # False when the link can't be resolved or the `download` policy denies
        # this user. Discarding it and acking anyway put a "done" mark on a
        # reaction that did nothing, which reads as success and is the one signal
        # the operator has. Ack only what happened.
        handled = await tiktok_actions.handle_reaction(
            self, chat_id, msg_id, user_id, emoji
        )
        if handled:
            await self._safe_set_reaction(chat_id, msg_id, _REACTION_ACKS["👍"])

    async def _reaction_request_refine(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """👎 → trigger /refine on the original query that produced this reply."""
        original_query: str = self._lookup_query_for_reply(chat_id, msg_id) or ""

        # Ack immediately so user knows the bot is composing
        await self._safe_set_reaction(chat_id, msg_id, _REACTION_ACKS["👎"])

        if not original_query:
            await self.send_message(
                chat_id,
                _t("tg.react.retry_hint"),
                parse_mode="HTML",
            )
            return

        # Delegate to the full refinement engine
        try:
            await self._handle_refine_cmd(
                chat_id=chat_id,
                user_id=user_id,
                text=f"/refine {original_query}",
            )
        except AttributeError:
            # Fallback: re-run the original query with an explicit "improve" hint
            if getattr(self, "on_message", None):
                typing_task = asyncio.create_task(self._keep_typing(chat_id))
                try:
                    response = await self.on_message(
                        channel="telegram",
                        user_id=str(user_id),
                        message=original_query,
                        metadata={"tier_override": "big", "refine_signal": True},
                    )
                finally:
                    typing_task.cancel()
                    try:
                        await typing_task
                    except asyncio.CancelledError:
                        pass
                if response:
                    await self._send_response(
                        chat_id, response, original_query, user_id=user_id
                    )

    async def _reaction_bookmark_wiki(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """🔥 → save the bot reply text to the wiki inbox."""
        reply_text: str = self._lookup_reply_text(chat_id, msg_id) or ""

        if reply_text:
            try:
                import time

                from navig.platform.paths import config_dir as _config_dir

                wiki_inbox = _config_dir() / "wiki" / "inbox"
                wiki_inbox.mkdir(parents=True, exist_ok=True)
                ts = int(time.time())
                note_path = wiki_inbox / f"reaction_bookmark_{ts}.md"
                from navig.core.yaml_io import atomic_write_text

                atomic_write_text(
                    note_path,
                    "---\n"
                    "source: telegram_reaction\n"
                    f"timestamp: {ts}\n"
                    f"chat_id: {chat_id}\n"
                    "---\n\n"
                    f"{reply_text}\n",
                )
                await self.send_message(chat_id, _t("tg.react.wiki_added"), parse_mode=None)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Wiki bookmark failed: %s", exc)
                await self.send_message(chat_id, _t("tg.react.noted_short"), parse_mode=None)
        else:
            await self.send_message(
                chat_id,
                _t("tg.react.noted"),
                parse_mode=None,
            )

        await self._safe_set_reaction(chat_id, msg_id, _REACTION_ACKS["🔥"])

    async def _reaction_explain_more(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """🤔 → ask the AI to elaborate on the bot reply."""
        reply_text: str = self._lookup_reply_text(chat_id, msg_id) or ""

        # Mirror 🤔 back so user sees the bot is thinking
        await self._safe_set_reaction(chat_id, msg_id, _REACTION_ACKS["🤔"])

        if not reply_text and not getattr(self, "on_message", None):
            await self.send_message(
                chat_id,
                _t("tg.react.not_found"),
                parse_mode=None,
            )
            return

        prompt = (
            "Please elaborate further on this response. "
            "Add depth, concrete examples, and any relevant context:\n\n"
            f"{reply_text}"
            if reply_text
            else "Please elaborate on your previous response with more depth and examples."
        )

        if getattr(self, "on_message", None):
            typing_task = asyncio.create_task(self._keep_typing(chat_id))
            try:
                response = await self.on_message(
                    channel="telegram",
                    user_id=str(user_id),
                    message=prompt,
                    metadata={"tier_override": "big"},
                )
            finally:
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError:
                    pass
            if response:
                await self._send_response(chat_id, response, prompt, user_id=user_id)

    async def _reaction_pin_message(
        self, chat_id: int, msg_id: int, user_id: int, emoji: str
    ) -> None:
        """💯 → pin the message (group chats only)."""
        if not self._is_group_chat_id(chat_id):
            await self.send_message(
                chat_id,
                _t("tg.react.pin_groups_only"),
                parse_mode=None,
            )
            return

        try:
            result = await self._api_call(
                "pinChatMessage",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "disable_notification": True,
                },
            )
            if result is not None:
                await self._safe_set_reaction(chat_id, msg_id, "📌")
            else:
                await self.send_message(
                    chat_id,
                    _t("tg.react.pin_no_rights"),
                    parse_mode=None,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Reaction pin failed for msg=%s chat=%s: %s", msg_id, chat_id, exc)
            await self.send_message(
                chat_id,
                _t("tg.react.pin_failed"),
                parse_mode=None,
            )

    # ------------------------------------------------------------------
    # Ring-buffer helpers (delegates to SessionManager)
    # ------------------------------------------------------------------

    def _record_bot_reply(
        self, chat_id: int, msg_id: int, original_query: str, reply_text: str
    ) -> None:
        """Record a bot reply → (original_query, reply_text) for later reaction lookups."""
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            sm.record_bot_reply(chat_id, msg_id, original_query, reply_text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not record bot reply in ring buffer: %s", exc)

    def _lookup_query_for_reply(self, chat_id: int, msg_id: int) -> str | None:
        """Return the original user query that produced bot message *msg_id*."""
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            return sm.get_query_for_bot_reply(chat_id, msg_id)
        except Exception:  # noqa: BLE001
            return None

    def _lookup_reply_text(self, chat_id: int, msg_id: int) -> str | None:
        """Return the stored text of bot message *msg_id*."""
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            return sm.get_reply_text_for_msg(chat_id, msg_id)
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _safe_set_reaction(self, chat_id: int, msg_id: int, emoji: str) -> None:
        """Set a reaction on a message; swallow all errors (non-critical)."""
        if not emoji:
            return
        try:
            await self._api_call(
                "setMessageReaction",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reaction": [{"type": "emoji", "emoji": emoji}],
                    "is_big": False,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Reaction ack failed (non-fatal) for msg=%s: %s", msg_id, exc)

    def _get_reactions_config(self) -> dict:
        """Return the reactions sub-config from the config manager (best-effort)."""
        try:
            from navig.config import get_config_manager
            from navig.core.coerce import coerce_bool

            cm = get_config_manager()
            tg = cm.get("telegram") or {}
            # coerce_bool: `navig config set telegram.reactions_enabled false` stores
            # the string "false" (bool("false") is True), so a raw read would leave
            # reactions ON after the operator disabled them.
            # AND with the Groups & forums extension: the per-feature key keeps
            # meaning exactly what it meant before, so a feature that is off
            # today stays off for two independent reasons.
            from navig.gateway.channels.telegram_extensions import is_enabled

            return {
                "reactions_enabled": coerce_bool(tg.get("reactions_enabled", True), default=True)
                and is_enabled("groups"),
            }
        except Exception:  # noqa: BLE001
            return {"reactions_enabled": True}
