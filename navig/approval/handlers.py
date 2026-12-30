"""Channel-specific approval handlers."""

import asyncio
from typing import TYPE_CHECKING, Any

from navig.console_helper import get_console
from navig.debug_logger import get_debug_logger

from .manager import ApprovalRequest

if TYPE_CHECKING:
    from .manager import ApprovalManager

logger = get_debug_logger()


class TelegramApprovalHandler:
    """
    Telegram-specific approval handler.

    Uses inline keyboards for approval buttons.
    """

    def __init__(
        self,
        manager: "ApprovalManager",
        bot: Any = None,
        owner_chat_id: int | None = None,
    ):
        self.manager = manager
        self.bot = bot
        self.owner_chat_id = owner_chat_id

        # Register for approval requests
        self.manager.on_request(self.on_approval_request)

    async def on_approval_request(self, request: ApprovalRequest):
        """Send the approval prompt to Telegram, with buttons that resolve it.

        This used to be unreachable four ways over, which is why every approval on
        a live install expired unanswered (55 of them on the operator's machine,
        all `channel=mission`, all auto-denied on a 120 s timeout):

          1. the class was never instantiated anywhere;
          2. it early-returned unless `request.channel == "telegram"` — but the
             requests that need a human are raised by the *mission* channel, not
             by Telegram;
          3. it imported `telegram` (python-telegram-bot), which is NOT a
             dependency here, so the import raised straight into the broad
             `except` below and logged a failure nobody read;
          4. it sent `reply_markup=<PTB object>`, while this codebase's channel
             takes `keyboard: list[list[dict]]`.

        The response half was already wired — the channel's `on_approval_response`
        seam routes a tap into `manager.respond()`. Only the ASKING was missing.
        """
        if not self.bot:
            return
        # `cli` answers in the terminal it was typed in; everything else (mission,
        # api, gateway) has no interactive surface and is exactly what needs a
        # Telegram prompt.
        if request.channel == "cli":
            return

        try:
            chat_id = self._resolve_chat_id(request)
            if chat_id is None:
                logger.warning(
                    "Approval %s has no Telegram destination (user_id=%r) — not sent",
                    request.id, request.user_id,
                )
                return

            message = self._card_text(request)

            keyboard = self._approval_keyboard(request.id)
            # Tagged `system`: approval cards are day-bound noise once expired or
            # answered — swept the next morning when telegram.system_cleanup is on.
            from navig.telegram import chat_tidy

            with chat_tidy.routine("system"):
                sent = await self.bot.send_message(
                    chat_id=int(chat_id),
                    text=message,
                    parse_mode="HTML",
                    keyboard=keyboard,
                )
            # Remember which card asks it, so the tidy keeps it until answered/expired.
            mid = sent.get("message_id") if isinstance(sent, dict) else None
            if isinstance(mid, int):
                from navig.approval import journal

                journal.note_card(request.id, int(chat_id), mid)
        except Exception as e:  # noqa: BLE001 - a prompt must never break the request
            logger.error("Failed to send Telegram approval request: %s", e)

    @staticmethod
    def _card_text(request: ApprovalRequest) -> str:
        """The prompt, in the operator's language.

        A tool call is shown verbatim (escaped only): that text IS the decision, and
        reading `rm *.log *.tmp` as Markdown would hide the asterisks. A mission's
        description is prose, so its Markdown is rendered.
        """
        import html

        from navig.core import i18n

        emoji = {"confirm": "⚠️", "dangerous": "🚨"}.get(request.level.value, "❓")
        desc = str(getattr(request, "description", "") or "").strip()
        if desc in (request.command, f"Execute: {request.command}"):
            desc = ""
        lines = [f"{emoji} <b>{html.escape(i18n.t('approval.card.title'))}</b>", ""]
        if request.channel == "mission":
            from navig.gateway.channels.telegram_html import md_to_html

            lines.append(f"<b>{html.escape(request.command)}</b>")
            if desc:
                lines.append(md_to_html(desc[:600]))
        else:
            lines.append(f"<code>{html.escape(request.command)}</code>")
            if desc:
                lines.append(html.escape(desc[:600]))
        if request.level.value == "dangerous":
            lines += ["", html.escape(i18n.t("approval.card.dangerous"))]
        if request.expires_at:
            until = i18n.t("approval.card.expires", time=request.expires_at.strftime("%H:%M"))
            lines += ["", f"<i>{html.escape(until)}</i>"]
        return "\n".join(lines)

    def _resolve_chat_id(self, request: ApprovalRequest) -> int | None:
        """Where to send. `request.user_id` is "system" for mission approvals, so
        fall back to the configured owner rather than crashing on int("system")."""
        raw = str(getattr(request, "user_id", "") or "").strip()
        if raw.lstrip("-").isdigit():
            return int(raw)
        if self.owner_chat_id:
            return int(self.owner_chat_id)
        return None

    def _approval_keyboard(self, request_id: str) -> list[list[dict]] | None:
        """Buttons the EXISTING callback dispatcher already understands.

        `telegram_keyboards` routes `action="approve"` / `"cancel"` through
        `_handle_approval_action`, which reads the request id out of
        `entry.extra`. Registering through the channel's own builder is what puts
        it there — a hand-rolled `callback_data` string would arrive with no entry
        and be answered "Button expired".
        """
        builder = getattr(self.bot, "_kb_builder", None)
        if builder is None:
            return None
        short = request_id[:24]
        extra = {"request_id": request_id}
        return [[
            builder._make_button("✅ Approve", "approve", short, extra=extra),
            builder._make_button("❌ Deny", "cancel", short, extra=extra),
        ]]

    async def handle_callback(self, callback_data: str, user_id: str) -> tuple[bool, str]:
        """
        Handle Telegram callback button press.

        Returns (success, message).
        """
        if ":" not in callback_data:
            return False, "Invalid callback data"

        action, request_id = callback_data.split(":", 1)

        if action not in ("approve", "deny"):
            return False, "Unknown action"

        approved = action == "approve"
        success = await self.manager.respond(request_id, approved)

        if success:
            result = "✅ Approved" if approved else "❌ Denied"
            return True, f"{result}: `{request_id}`"
        else:
            return False, "⚠️ Request not found or expired"


class CLIApprovalHandler:
    """
    CLI approval handler.

    Uses terminal prompts for interactive approval.
    """

    def __init__(self, manager: "ApprovalManager"):
        self.manager = manager

    async def prompt_approval(self, request: ApprovalRequest) -> bool:
        """
        Prompt user for approval in terminal.

        Returns True if approved.
        """
        from rich.prompt import Confirm

        console = get_console()

        level_emoji = {"confirm": "⚠️", "dangerous": "🚨"}.get(request.level.value, "❓")

        console.print(f"\n{level_emoji} [bold]Approval Required[/bold]")
        console.print(f"  Command: [cyan]{request.command}[/cyan]")
        console.print(f"  Level: [yellow]{request.level.value}[/yellow]")
        console.print(f"  ID: [dim]{request.id}[/dim]")

        try:
            approved = Confirm.ask("Approve this command?", default=False)
            await self.manager.respond(request.id, approved)
            return approved
        except KeyboardInterrupt:
            await self.manager.respond(request.id, False)
            return False


class GatewayApprovalHandler:
    """
    Gateway API approval handler.

    Exposes approval via REST endpoints.
    """

    def __init__(self, manager: "ApprovalManager"):
        self.manager = manager

    async def handle_request(self, data: dict) -> dict:
        """Handle approval request via API."""
        command = data.get("command")
        session_key = data.get("session_key", "api:default")
        channel = data.get("channel", "api")
        user_id = data.get("user_id", "anonymous")
        description = data.get("description")

        if not command:
            return {"error": "Missing 'command' field"}

        # Non-blocking: create request and return immediately
        # Caller must poll or wait for WebSocket notification
        if data.get("async", False):
            request_id = await self._create_async_request(
                command, session_key, channel, user_id, description
            )
            return {"request_id": request_id, "status": "pending"}

        # Blocking: wait for approval
        approved = await self.manager.request_approval(
            command=command,
            session_key=session_key,
            channel=channel,
            user_id=user_id,
            description=description,
        )

        return {"approved": approved, "command": command}

    async def _create_async_request(
        self,
        command: str,
        session_key: str,
        channel: str,
        user_id: str,
        description: str | None,
    ) -> str:
        """Create an async approval request that doesn't block."""
        import uuid
        from datetime import datetime, timedelta

        request_id = str(uuid.uuid4())[:8]
        expires_at = datetime.now() + timedelta(seconds=self.manager.policy.timeout_seconds)

        from .manager import ApprovalRequest

        level = self.manager.policy.classify_command(command)

        request = ApprovalRequest(
            id=request_id,
            command=command,
            level=level,
            description=description or f"Execute: {command}",
            session_key=session_key,
            channel=channel,
            user_id=user_id,
            expires_at=expires_at,
        )

        self.manager._pending[request_id] = request

        # Notify callbacks
        for callback in self.manager._on_request_callbacks:
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(request)
                else:
                    callback(request)
            except Exception as e:
                logger.error("Approval callback error: %s", e)

        return request_id

    async def handle_respond(self, request_id: str, approved: bool) -> dict:
        """Handle approval response via API."""
        success = await self.manager.respond(request_id, approved)

        if success:
            return {"ok": True, "approved": approved, "request_id": request_id}
        else:
            return {"error": "Request not found or expired"}

    def handle_list_pending(self, channel: str | None = None) -> dict:
        """List pending approval requests."""
        pending = self.manager.get_pending(channel=channel)
        return {"pending": pending, "count": len(pending)}
