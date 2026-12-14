"""Telegram Messengers Hub — /messengers command and msg:* callback handlers.

``TelegramMessengersMixin`` provides an inline keyboard hub for viewing and
configuring outbound messaging adapters: SMS (Twilio/Vonage), WhatsApp Cloud,
Discord, and the built-in Telegram adapter.

Injected lazily by :class:`~navig.gateway.channels.telegram.TelegramChannel`
dispatch, following the same pattern as ``TelegramMessagingMixin``.
Callback routing is wired in
:class:`~navig.gateway.channels.telegram_keyboards.CallbackHandler` via the
``msg:`` prefix.
"""

from __future__ import annotations

import html
import logging
from typing import Any

from navig.core.i18n import t as _tr

logger = logging.getLogger(__name__)

# ── Per-adapter display metadata ─────────────────────────────────────────────

_ADAPTER_DISPLAY: dict[str, dict[str, str]] = {
    "telegram": {
        "label": "Telegram",
        "icon": "💬",
        "desc": "tg.msgr.desc_telegram",
        "docs": "",
    },
    "sms": {
        "label": "SMS  (Twilio / Vonage)",
        "icon": "📱",
        "desc": "tg.msgr.desc_sms",
        "docs": "https://console.twilio.com",
    },
    "whatsapp": {
        "label": "WhatsApp",
        "icon": "💚",
        "desc": "tg.msgr.desc_whatsapp",
        "docs": "https://developers.facebook.com/docs/whatsapp/cloud-api",
    },
    "discord": {
        "label": "Discord",
        "icon": "🎮",
        "desc": "tg.msgr.desc_discord",
        "docs": "https://discord.com/developers/applications",
    },
}

# Vault keys that must all be present for an adapter to be considered configured
_ADAPTER_VAULT_GROUPS: dict[str, list[list[str]]] = {
    # SMS: Twilio OR Vonage credential set must be complete
    "sms": [
        ["twilio_account_sid", "twilio/account_sid"],
        ["twilio_auth_token", "twilio/auth_token"],
        ["twilio_phone_number", "twilio/phone_number"],
    ],
    "whatsapp": [
        ["whatsapp_cloud_token", "whatsapp/access_token"],
        ["whatsapp_phone_number_id", "whatsapp/phone_number_id"],
    ],
    "discord": [
        ["discord_bot_token", "discord/bot_token"],
    ],
}

# Setup commands shown in the detail view
_ADAPTER_VAULT_SETUP: dict[str, list[tuple[str, str]]] = {
    "sms": [
        ("Account SID", "navig vault set twilio_account_sid ACxxxxxxx"),
        ("Auth Token", "navig vault set twilio_auth_token xxxxxxxx"),
        ("From Number", "navig vault set twilio_phone_number +1234567890"),
    ],
    "whatsapp": [
        ("Access Token", "navig vault set whatsapp_cloud_token EAAxxxxxxx"),
        ("Phone Number ID", "navig vault set whatsapp_phone_number_id 123456"),
    ],
    "discord": [
        ("Bot Token", "navig vault set discord_bot_token MTxxxxxxx"),
    ],
}

_ADAPTER_ORDER = ["telegram", "sms", "whatsapp", "discord"]


# ── Helpers ──────────────────────────────────────────────────────────────────

def _vault_get(key: str) -> str:
    try:
        from navig.vault.core import get_vault, reveal_secret

        v = get_vault()
        if v is None:
            return ""
        # reveal_secret unwraps the SecretStr; the old bare .strip() raised and was
        # swallowed, so this returned "" even when the secret existed.
        return reveal_secret(v, key)
    except Exception:
        return ""


def _check_vault_group(keys: list[str]) -> bool:
    """Return True if at least one key in the list has a non-empty vault value."""
    return any(_vault_get(k) for k in keys)


def _adapter_vault_status(name: str) -> tuple[bool, list[str]]:
    """Return ``(all_present, list_of_missing_group_labels)`` for an adapter."""
    groups = _ADAPTER_VAULT_GROUPS.get(name, [])
    if not groups:
        return True, []
    missing: list[str] = []
    for group in groups:
        if not _check_vault_group(group):
            # Use the primary key name as the missing label
            missing.append(group[0])
    return (len(missing) == 0), missing


def _get_adapter_enabled(name: str) -> bool:
    try:
        from navig.config import get_config_manager

        cfg = get_config_manager()
        return bool(cfg.global_config.get("adapters", {}).get(name, {}).get("enabled", False))
    except Exception:
        return False


def _registry_available(name: str) -> bool:
    try:
        from navig.messaging.adapter_registry import get_adapter_registry

        return get_adapter_registry().is_available(name)
    except Exception:
        return False


# ── Mixin ────────────────────────────────────────────────────────────────────

class TelegramMessengersMixin:
    """Mixin exposing the ``/messengers`` hub and ``msg:*`` callback handlers.

    Methods are called via :func:`functools.partial` injection in
    :class:`~navig.gateway.channels.telegram.TelegramChannel`.
    """

    # ── Main hub ─────────────────────────────────────────────────────────────

    async def _handle_messengers(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Render the Messaging Adapters Hub inline keyboard."""
        lines: list[str] = [_tr("tg.msgr.hub_title")]
        keyboard_rows: list[list[dict[str, Any]]] = []

        any_active = False

        for name in _ADAPTER_ORDER:
            info = _ADAPTER_DISPLAY.get(name, {})
            label = info.get("label", name.title())
            icon = info.get("icon", "•")

            if name == "telegram":
                is_active = True
                vault_ok = True
                missing: list[str] = []
                enabled = True
            else:
                vault_ok, missing = _adapter_vault_status(name)
                enabled = _get_adapter_enabled(name)
                is_active = _registry_available(name)

            if is_active:
                any_active = True
                status_icon = "✅"
            elif vault_ok and not enabled:
                status_icon = "⚡"
            elif missing:
                status_icon = "🔒"
            else:
                status_icon = "⏸"

            btn_text = f"{icon}  {label}  {status_icon}"

            keyboard_rows.append([{"text": btn_text, "callback_data": f"msg:detail:{name}"}])

        # ── Action row ────────────────────────────────────────────────────
        action_row: list[dict[str, Any]] = [
            {"text": _tr("tg.msg.btn_contacts"), "callback_data": "msg:contacts"},
            {"text": _tr("tg.msg.btn_threads"), "callback_data": "msg:threads"},
        ]
        if any_active:
            action_row.append({"text": _tr("tg.msg.btn_refresh"), "callback_data": "msg:refresh"})
        keyboard_rows.append(action_row)

        if message_id:
            keyboard_rows.append([
                {"text": _tr("tg.msg.btn_back"), "callback_data": "nav:back"},
                {"text": _tr("tg.msg.btn_home"), "callback_data": "nav:home"},
            ])
        keyboard_rows.append([{"text": _tr("tg.msg.btn_close"), "callback_data": "msg:close"}])

        payload = "\n".join(lines)
        if message_id:
            try:
                await self.edit_message(  # type: ignore[attr-defined]
                    chat_id, message_id, payload,
                    parse_mode="HTML", keyboard=keyboard_rows,
                )
                return
            except Exception:
                pass
        await self.send_message(  # type: ignore[attr-defined]
            chat_id, payload, parse_mode="HTML", keyboard=keyboard_rows,
        )

    # ── Callback dispatcher (invoked from CallbackHandler via msg: prefix) ───

    async def _handle_messengers_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int | None,
        user_id: int,
    ) -> None:
        """Route ``msg:*`` callback data from inline button presses."""
        try:
            await self._api_call(  # type: ignore[attr-defined]
                "answerCallbackQuery", {"callback_query_id": cb_id}
            )
        except Exception:
            pass

        if cb_data == "msg:close":
            try:
                await self.delete_message(chat_id, message_id)  # type: ignore[attr-defined]
            except Exception:
                pass
            return

        if cb_data in ("msg:back", "msg:refresh"):
            await TelegramMessengersMixin._handle_messengers(self, chat_id, user_id, message_id)
            return

        if cb_data == "msg:contacts":
            try:
                import functools

                from navig.gateway.channels.telegram_messaging_mixin import TelegramMessagingMixin
                handler = functools.partial(TelegramMessagingMixin._handle_messaging_contacts, self)
                await handler(chat_id=chat_id, user_id=user_id, text="")
            except Exception as exc:
                logger.debug("msg:contacts delegation failed: %s", exc)
                await self.send_message(  # type: ignore[attr-defined]
                    chat_id, _tr("tg.msg.use_contacts_cmd"), parse_mode="HTML",
                )
            return

        if cb_data == "msg:threads":
            try:
                import functools

                from navig.gateway.channels.telegram_messaging_mixin import TelegramMessagingMixin
                handler = functools.partial(TelegramMessagingMixin._handle_messaging_threads, self)
                await handler(chat_id=chat_id, user_id=user_id, text="")
            except Exception as exc:
                logger.debug("msg:threads delegation failed: %s", exc)
                await self.send_message(  # type: ignore[attr-defined]
                    chat_id,
                    _tr("tg.msg.use_threads_cmd"),
                    parse_mode="HTML",
                )
            return

        if cb_data.startswith("msg:detail:"):
            name = cb_data[len("msg:detail:"):]
            await TelegramMessengersMixin._show_messenger_detail(self, chat_id, message_id, user_id, name)
            return

        if cb_data.startswith("msg:enable:"):
            name = cb_data[len("msg:enable:"):]
            await TelegramMessengersMixin._enable_messenger_adapter(self, chat_id, message_id, user_id, name)
            return

        # Unknown msg: callback — silently ignore
        logger.debug("Unknown msg: callback: %s", cb_data)

    # ── Detail view ──────────────────────────────────────────────────────────

    async def _show_messenger_detail(
        self,
        chat_id: int,
        message_id: int | None,
        user_id: int,
        name: str,
    ) -> None:
        """Show configuration status and setup instructions for one adapter."""
        info = _ADAPTER_DISPLAY.get(name, {})
        label = info.get("label", name.title())
        icon = info.get("icon", "•")
        desc = _tr(info["desc"]) if info.get("desc") else ""
        docs = info.get("docs", "")

        lines: list[str] = [
            f"<b>{icon} {html.escape(label)}</b>",
            f"<i>{html.escape(desc)}</i>",
        ]
        if docs:
            lines.append(_tr("tg.msgr.docs_link", url=html.escape(docs)))
        lines.append("")

        keyboard_rows: list[list[dict[str, Any]]] = []

        if name == "telegram":
            lines += [
                _tr("tg.msgr.builtin_title"),
                "",
                _tr("tg.msgr.builtin_body"),
                "",
                _tr("tg.msgr.builtin_other"),
                "<code>/send @contact sms Hello!</code>",
                "<code>/sms @contact Your message</code>",
                "<code>/wa @contact Your message</code>",
            ]
        else:
            vault_ok, missing = _adapter_vault_status(name)
            enabled = _get_adapter_enabled(name)
            is_active = _registry_available(name)

            if is_active:
                lines += [
                    _tr("tg.msgr.active_title"),
                    "",
                    _tr("tg.msgr.quick_send", name=name),
                ]
            elif vault_ok and not enabled:
                lines += [
                    _tr("tg.msgr.creds_title"),
                    "",
                    _tr("tg.msgr.enable_now"),
                    f"<code>navig config set adapters.{html.escape(name)}.enabled true</code>",
                    _tr("tg.msgr.then_restart"),
                ]
                keyboard_rows.append([{
                    "text": _tr("tg.msg.btn_enable", label=label.split("(")[0].strip()),
                    "callback_data": f"msg:enable:{name}",
                }])
            else:
                setup_steps = _ADAPTER_VAULT_SETUP.get(name, [])
                lines.append(_tr("tg.msgr.setup_title"))
                lines.append("")
                if setup_steps:
                    lines.append(_tr("tg.msgr.step1"))
                    for _, cmd in setup_steps:
                        lines.append(f"<code>{html.escape(cmd)}</code>")
                    lines.append("")
                lines += [
                    _tr("tg.msgr.step2"),
                    f"<code>navig config set adapters.{html.escape(name)}.enabled true</code>",
                    "",
                    _tr("tg.msgr.step3"),
                    "<code>navig service restart</code>",
                    "",
                    _tr("tg.msgr.wizard"),
                    "<code>navig init --messaging</code>",
                ]
                if missing:
                    lines.append("")
                    lines.append(_tr("tg.msgr.missing_keys"))
                    for k in missing:
                        lines.append(f"  • <code>{html.escape(k)}</code>")

        lines.append("")

        keyboard_rows.append([
            {"text": _tr("tg.msg.btn_back_adapters"), "callback_data": "msg:back"},
            {"text": _tr("tg.msg.btn_close"), "callback_data": "msg:close"},
        ])

        payload = "\n".join(lines)
        if message_id:
            try:
                await self.edit_message(  # type: ignore[attr-defined]
                    chat_id, message_id, payload,
                    parse_mode="HTML", keyboard=keyboard_rows,
                )
                return
            except Exception:
                pass
        await self.send_message(  # type: ignore[attr-defined]
            chat_id, payload, parse_mode="HTML", keyboard=keyboard_rows,
        )

    # ── Enable adapter in-place ───────────────────────────────────────────────

    async def _enable_messenger_adapter(
        self,
        chat_id: int,
        message_id: int | None,
        user_id: int,
        name: str,
    ) -> None:
        """Write ``adapters.NAME.enabled = true`` to global config."""
        try:
            from navig.config import get_config_manager

            cfg_mgr = get_config_manager()
            adapters = dict(cfg_mgr.global_config.get("adapters", {}))
            adapter_cfg = dict(adapters.get(name, {}))
            adapter_cfg["enabled"] = True
            adapters[name] = adapter_cfg
            cfg_mgr.update_global_config({"adapters": adapters})

            info = _ADAPTER_DISPLAY.get(name, {})
            label = html.escape(info.get("label", name.title()))
            await self.send_message(  # type: ignore[attr-defined]
                chat_id,
                _tr("tg.msg.adapter_enabled", label=label),
                parse_mode="HTML",
            )
        except Exception as exc:
            await self.send_message(  # type: ignore[attr-defined]
                chat_id,
                _tr("tg.msg.adapter_enable_failed", error=html.escape(str(exc))),
                parse_mode="HTML",
            )
