"""
Telegram Messaging Commands Mixin — Handler implementations for /send, /sms,
/wa, /thread, /threads, /contact, /contacts, /reply slash commands.

Mixed into the Telegram channel adapter alongside ``TelegramCommandsMixin``.
Each handler method corresponds to a :data:`SlashCommandEntry` registered in
``_SLASH_REGISTRY`` with ``category="messaging"``.

Expects ``self`` to be a :class:`TelegramChannel` instance providing:
- ``send_message(chat_id, text, parse_mode=...)``
- ``allowed_users: set[int]``

Handlers follow the existing dispatch convention: individual ``**kwargs``
injected by the ``_SLASH_REGISTRY`` dispatcher (``chat_id``, ``user_id``,
``text``, ``metadata``, ``session``, ``is_group``, ``username``).
"""

from __future__ import annotations

import html
import logging
from typing import Any

from navig.core.i18n import t as _tr

logger = logging.getLogger(__name__)

# Known network aliases accepted by /send
_NETWORK_ALIASES: dict[str, str] = {
    "sms": "sms",
    "whatsapp": "whatsapp",
    "wa": "whatsapp",
    "whatsapp_cloud": "whatsapp",
    "discord": "discord",
    "telegram": "telegram",
    "tg": "telegram",
    "matrix": "matrix",
    "mx": "matrix",
    "signal": "signal",
}


def _extract_json(raw: str) -> dict | None:
    """Pull the first JSON object out of an LLM reply (tolerates code fences)."""
    if not raw:
        return None
    import json as _json

    s = raw.strip()
    a, b = s.find("{"), s.rfind("}")
    if a == -1 or b == -1 or b < a:
        return None
    try:
        return _json.loads(s[a : b + 1])
    except Exception:
        return None


class TelegramMessagingMixin:
    """
    Mixin providing messaging slash-command handlers for TelegramChannel.

    All public ``_handle_messaging_*`` methods match :data:`SlashCommandEntry`
    ``handler`` names in the *messaging* category of ``_SLASH_REGISTRY``.
    """

    # ── /send @alias [network] message ────────────────────────

    async def _handle_messaging_send(
        self, chat_id: int, text: str = "", user_id: int = 0, **_: Any
    ) -> None:
        """Route a message through the unified messaging layer."""
        args = text.split() if text else []
        # Strip leading "/send" if the dispatcher passed the full text
        if args and args[0].lower() in ("/send",):
            args = args[1:]

        if len(args) < 2:
            await self.send_message(
                chat_id,
                _tr("tg.msg.send_usage"),
                parse_mode="HTML",
            )
            return

        target = args[0]
        network: str | None = None

        if len(args) >= 3 and args[1].lower() in _NETWORK_ALIASES:
            network = _NETWORK_ALIASES[args[1].lower()]
            body = " ".join(args[2:])
        else:
            body = " ".join(args[1:])

        if not body.strip():
            await self.send_message(chat_id, _tr("tg.msg.body_empty"))
            return

        try:
            receipt = await self._messaging_dispatch(target, body, network=network)
            if receipt.ok:
                status = _tr("tg.msg.sent_via", adapter=html.escape(receipt.adapter or "adapter"))
                if receipt.message_id:
                    status += f" (<code>{html.escape(str(receipt.message_id))}</code>)"
                await self.send_message(chat_id, status, parse_mode="HTML")
            else:
                await self.send_message(chat_id, _tr("tg.msg.send_failed", error=receipt.error))
        except Exception as exc:
            logger.error("messaging_send_error | target=%s | %s", target, exc)
            await self.send_message(chat_id, _tr("tg.msg.error", error=exc))

    # ── /sms @alias message ───────────────────────────────────

    async def _handle_messaging_sms(
        self, chat_id: int, text: str = "", user_id: int = 0, **_: Any
    ) -> None:
        """Shortcut for ``/send @alias sms message``."""
        args = text.split() if text else []
        if args and args[0].lower() in ("/sms",):
            args = args[1:]

        if len(args) < 2:
            await self.send_message(chat_id, _tr("tg.msg.sms_usage"), parse_mode="HTML")
            return

        target = args[0]
        body = " ".join(args[1:])
        try:
            receipt = await self._messaging_dispatch(target, body, network="sms")
            if receipt.ok:
                await self.send_message(
                    chat_id,
                    _tr("tg.msg.sms_sent", id=receipt.message_id or "ok"),
                    parse_mode="HTML",
                )
            else:
                await self.send_message(chat_id, _tr("tg.msg.sms_failed", error=receipt.error))
        except Exception as exc:
            await self.send_message(chat_id, _tr("tg.msg.error", error=exc))

    # ── Natural-language messaging (voice or text) ────────────
    async def _try_nl_messaging_intent(
        self, chat_id: int, text: str, metadata: dict | None = None, *, user_id: int = 0
    ) -> bool:
        """Detect a free-form 'send SMS/message to <contact>' instruction (any
        language, incl. a requested translation) and turn it into a DRAFT card.
        Returns True when handled. Powers voice commands like
        «Навиг отправь смс Алексу на французском "Привет бро"»: the text is parsed
        by the LLM and translated if asked — and then NOTHING is sent until the
        operator taps ✅ Send on the card (``navig.telegram.send_drafts``). An LLM's
        reading of free text is never the last step before a real message leaves."""
        low = (text or "").lower()
        # Cheap gate: only spend an LLM call when a messaging channel is named.
        if not any(g in low for g in ("sms", "смс", "whatsapp", "ватсап", "envoie", "manda")):
            return False

        # Give the model the known contacts so it can map "Алексу"/"Alex" → alias.
        try:
            from navig.store.contacts import get_contact_store

            rows = get_contact_store().list_contacts(limit=200)
            contacts_blurb = ", ".join(
                f"{c.alias} ({c.display_name})" if getattr(c, "display_name", "") else c.alias
                for c in rows
            ) or "(none)"
        except Exception:
            contacts_blurb = "(unavailable)"

        from navig.llm.generate import llm_generate

        sys = (
            "Convert the user's instruction into a messaging action. The user may "
            "speak any language. Reply with ONE JSON object and nothing else:\n"
            '{"is_send": bool, "contact": str, "channel": "sms|whatsapp|telegram", '
            '"language": str|null, "message": str}\n'
            "- is_send: true ONLY if they clearly want to send a message to someone.\n"
            "- contact: the recipient; match one of the known contact aliases if possible.\n"
            "- channel: the network to use (default \"sms\").\n"
            "- language: the language they asked to send IN (e.g. \"French\"), else null.\n"
            "- message: the body, TRANSLATED into `language` if given, else the original. "
            "Output only the exact words to send."
        )
        user = f"Instruction: {text}\nKnown contacts (alias — name): {contacts_blurb}"
        try:
            raw = llm_generate(
                messages=[{"role": "system", "content": sys}, {"role": "user", "content": user}],
                mode="big_tasks", temperature=0.2, max_tokens=400,
            )
        except Exception:
            return False

        data = _extract_json(raw)
        if not data or not data.get("is_send"):
            return False
        contact = str(data.get("contact") or "").strip()
        message = str(data.get("message") or "").strip()
        channel = _NETWORK_ALIASES.get((data.get("channel") or "sms").strip().lower(), "sms")
        if not contact or not message:
            return False

        from navig.telegram import send_drafts

        draft = send_drafts.create(
            chat_id=chat_id,
            user_id=user_id or chat_id,
            contact=contact,
            channel=channel,
            message=message,
            language=(str(data.get("language")).strip() or None) if data.get("language") else None,
        )
        card_text, keyboard = send_drafts.card(draft)
        await self.send_message(chat_id, card_text, parse_mode="HTML", keyboard=keyboard)
        return True

    # ── /wa @alias message ────────────────────────────────────

    async def _handle_messaging_wa(
        self, chat_id: int, text: str = "", user_id: int = 0, **_: Any
    ) -> None:
        """Shortcut for ``/send @alias whatsapp message``."""
        args = text.split() if text else []
        if args and args[0].lower() in ("/wa",):
            args = args[1:]

        if len(args) < 2:
            await self.send_message(chat_id, _tr("tg.msg.wa_usage"), parse_mode="HTML")
            return

        target = args[0]
        body = " ".join(args[1:])
        try:
            receipt = await self._messaging_dispatch(target, body, network="whatsapp")
            if receipt.ok:
                await self.send_message(
                    chat_id,
                    _tr("tg.msg.wa_sent", id=receipt.message_id or "ok"),
                    parse_mode="HTML",
                )
            else:
                await self.send_message(chat_id, _tr("tg.msg.wa_failed", error=receipt.error))
        except Exception as exc:
            await self.send_message(chat_id, _tr("tg.msg.error", error=exc))

    # ── /thread [id] ──────────────────────────────────────────

    async def _handle_messaging_thread(self, chat_id: int, text: str = "", **_: Any) -> None:
        """Show thread details by ID, or fall through to ``/threads``."""
        args = text.split() if text else []
        if args and args[0].lower() in ("/thread",):
            args = args[1:]

        from navig.store.threads import get_thread_store

        store = get_thread_store()

        if args:
            try:
                thread_id = int(args[0])
            except ValueError:
                await self.send_message(chat_id, _tr("tg.msg.thread_usage"), parse_mode="HTML")
                return

            thread = store.get_by_id(thread_id)
            if thread is None:
                await self.send_message(chat_id, _tr("tg.msg.thread_not_found", id=thread_id))
                return

            lines = [
                _tr("tg.msg.thread_title", id=thread.id),
                _tr("tg.msg.field_adapter", value=html.escape(str(thread.adapter))),
                _tr("tg.msg.field_remote", value=html.escape(str(thread.remote_conversation_id))),
                _tr(
                    "tg.msg.field_contact",
                    value=html.escape(str(thread.contact_alias or _tr("tg.msg.none"))),
                ),
                _tr("tg.msg.field_status", value=html.escape(str(thread.status))),
                _tr("tg.msg.field_last_active", value=html.escape(str(thread.last_active))),
            ]
            await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML")
        else:
            await self._handle_messaging_threads(chat_id=chat_id, text="")

    # ── /threads [adapter] ────────────────────────────────────

    async def _handle_messaging_threads(self, chat_id: int, text: str = "", **_: Any) -> None:
        """List active conversation threads, optionally filtered by adapter."""
        args = text.split() if text else []
        if args and args[0].lower() in ("/threads",):
            args = args[1:]

        from navig.store.threads import get_thread_store

        store = get_thread_store()
        adapter_filter = args[0] if args else None
        threads = store.list_threads(adapter=adapter_filter, limit=20)

        if not threads:
            await self.send_message(chat_id, _tr("tg.msg.no_threads"))
            return

        lines = [_tr("tg.msg.threads_title") + "\n"]
        for t in threads:
            alias_str = (
                f"@{html.escape(t.contact_alias)}" if t.contact_alias else _tr("tg.msg.unknown")
            )
            lines.append(
                f"  <code>#{t.id}</code> [{html.escape(str(t.adapter))}] {alias_str} — {html.escape(str(t.status))}"
            )
        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML")

    # ── /contact @alias ───────────────────────────────────────

    async def _handle_messaging_contact(self, chat_id: int, text: str = "", **_: Any) -> None:
        """Show contact details by alias."""
        args = text.split() if text else []
        if args and args[0].lower() in ("/contact",):
            args = args[1:]

        if not args:
            await self.send_message(chat_id, _tr("tg.msg.contact_usage"), parse_mode="HTML")
            return

        alias = args[0].lstrip("@")
        from navig.store.contacts import get_contact_store

        store = get_contact_store()
        contact = store.resolve_alias(alias)

        if contact is None:
            await self.send_message(chat_id, _tr("tg.msg.contact_not_found", alias=alias))
            return

        lines = [
            f"👤 <b>@{html.escape(contact.alias)}</b>",
            _tr(
                "tg.msg.field_name",
                value=html.escape(str(contact.display_name or _tr("tg.msg.none"))),
            ),
            _tr(
                "tg.msg.field_default",
                value=html.escape(str(contact.default_network or _tr("tg.msg.auto"))),
            ),
        ]
        if contact.routes:
            lines.append(_tr("tg.msg.routes"))
            for r in contact.routes:
                lines.append(
                    f"    • {html.escape(str(r.network))}: <code>{html.escape(str(r.address))}</code> (pri={html.escape(str(r.priority))})"
                )
        if contact.fallbacks:
            lines.append(
                _tr("tg.msg.fallbacks", value=html.escape(", ".join(contact.fallbacks)))
            )
        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML")

    # ── /contacts ─────────────────────────────────────────────

    async def _handle_messaging_contacts(self, chat_id: int, text: str = "", **_: Any) -> None:
        """List all contacts in the address book."""
        from navig.store.contacts import get_contact_store

        store = get_contact_store()
        contacts = store.list_contacts(limit=50)

        if not contacts:
            await self.send_message(
                chat_id,
                _tr("tg.msg.no_contacts"),
                parse_mode="HTML",
            )
            return

        lines = [_tr("tg.msg.contacts_title") + "\n"]
        for c in contacts:
            nets = ", ".join(r.network for r in c.routes) or _tr("tg.msg.no_routes")
            display = html.escape(str(c.display_name or _tr("tg.msg.unnamed")))
            lines.append(f"  @{html.escape(c.alias)} — {display} [{html.escape(nets)}]")
        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML")

    # ── /reply [thread_id] message ────────────────────────────

    async def _handle_messaging_reply(
        self, chat_id: int, text: str = "", user_id: int = 0, **_: Any
    ) -> None:
        """Reply to an existing conversation thread."""
        args = text.split() if text else []
        if args and args[0].lower() in ("/reply",):
            args = args[1:]

        if not args:
            await self.send_message(
                chat_id,
                _tr("tg.msg.reply_usage"),
                parse_mode="HTML",
            )
            return

        from navig.store.threads import get_thread_store

        store = get_thread_store()

        # Try to parse first arg as thread_id
        try:
            thread_id = int(args[0])
            body = " ".join(args[1:])
            if not body.strip():
                await self.send_message(chat_id, _tr("tg.msg.body_empty"))
                return
        except ValueError:
            # No explicit thread_id — only auto-select when exactly one open thread exists
            recent = store.list_threads(status="open", limit=2)
            if not recent:
                await self.send_message(chat_id, _tr("tg.msg.no_open_threads"))
                return
            if len(recent) > 1:
                await self.send_message(
                    chat_id,
                    _tr("tg.msg.many_open_threads"),
                    parse_mode="HTML",
                )
                return
            thread_id = recent[0].id
            body = " ".join(args)

        thread = store.get_by_id(thread_id)
        if thread is None:
            await self.send_message(chat_id, _tr("tg.msg.reply_thread_not_found", id=thread_id))
            return

        try:
            receipt = await self._messaging_reply_to_thread(thread, body)
            if receipt.ok:
                await self.send_message(
                    chat_id,
                    _tr("tg.msg.reply_sent", id=thread_id, adapter=html.escape(str(thread.adapter))),
                    parse_mode="HTML",
                )
            else:
                await self.send_message(chat_id, _tr("tg.msg.reply_failed", error=receipt.error))
        except Exception as exc:
            await self.send_message(chat_id, _tr("tg.msg.error", error=exc))

    # ── Internal dispatch helpers ─────────────────────────────

    async def _messaging_dispatch(
        self, target: str, body: str, *, network: str | None = None
    ) -> Any:
        """
        Resolve *target*, select adapter, send *body*, track delivery.

        Returns a :class:`~navig.messaging.adapter.DeliveryReceipt`.
        """
        from navig.messaging.adapter import DeliveryReceipt
        from navig.messaging.adapter_registry import get_adapter_registry
        from navig.messaging.delivery import get_delivery_tracker
        from navig.messaging.routing import RoutingEngine
        from navig.store.contacts import get_contact_store
        from navig.store.threads import get_thread_store

        engine = RoutingEngine(get_contact_store(), get_thread_store(), get_adapter_registry())
        decision = engine.resolve(target, network=network)
        adapter = get_adapter_registry().get(decision.adapter_name)
        if adapter is None:
            return DeliveryReceipt.failure(_tr("tg.msgr.adapter_unavailable", name=decision.adapter_name))

        tracker = get_delivery_tracker()
        delivery_id = tracker.record_send(
            adapter=decision.adapter_name,
            target=decision.resolved_target.address,
            contact_alias=decision.resolved_target.display_hint or None,
            compliance=decision.compliance_mode,
        )

        thread = await adapter.get_or_create_thread(
            f"{decision.adapter_name}:{decision.resolved_target.address}"
        )
        receipt = await adapter.send_message(thread.remote_conversation_id, body)
        tracker.apply_receipt(delivery_id, receipt)
        return receipt

    async def _messaging_reply_to_thread(self, thread: Any, body: str) -> Any:
        """Send *body* through an existing *thread*'s adapter."""
        from navig.messaging.adapter import DeliveryReceipt
        from navig.messaging.adapter_registry import get_adapter_registry
        from navig.messaging.delivery import get_delivery_tracker

        adapter = get_adapter_registry().get(thread.adapter)
        if adapter is None:
            return DeliveryReceipt.failure(_tr("tg.msgr.adapter_unavailable", name=thread.adapter))

        tracker = get_delivery_tracker()
        delivery_id = tracker.record_send(
            adapter=thread.adapter,
            target=thread.remote_conversation_id,
            contact_alias=thread.contact_alias,
            thread_id=thread.id,
        )

        receipt = await adapter.send_message(thread.remote_conversation_id, body)
        tracker.apply_receipt(delivery_id, receipt)

        from navig.store.threads import get_thread_store

        get_thread_store().touch(thread.id)
        return receipt
