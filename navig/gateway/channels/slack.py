"""Slack as a two-way channel: talk to NAVIG in a DM or by mentioning it.

Socket Mode — Slack pushes events down a websocket this process opens, so no public
URL and no request-signing endpoint are needed. Each envelope is acknowledged at
once (Slack retries an unacked one after a few seconds), then answered in the same
thread through ``chat.postMessage``.

Fail-closed: only Slack user ids in ``slack.allowed_users`` reach the agent, and a
Slack message never runs ``navig …`` as a subprocess (``allow_cli=False``) — a
workspace is shared, and a compromised member account must not become a shell.

Setup: a Slack app with Socket Mode on, an app-level token (``xapp-…``,
``connections:write``) and a bot token (``xoxb-…``, ``chat:write``, ``im:history``,
``app_mentions:read``), subscribed to ``message.im`` and ``app_mention``::

    navig vault set slack/bot_token      # xoxb-…
    navig vault set slack/app_token      # xapp-…
    navig config set slack.allowed_users U012345
    navig config set slack.enabled true
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

_API = "https://slack.com/api"
_MAX_MESSAGE = 3900  # Slack truncates a text block at 4,000 characters
_MAX_PARTS = 4
_RECONNECT_S = (1, 2, 5, 15, 30, 60)
_BOT_REF = "vault://slack/bot_token"
_APP_REF = "vault://slack/app_token"
_LEADING_MENTION = re.compile(r"^\s*<@[A-Z0-9]+(?:\|[^>]*)?>\s*")

MessageHandler = Callable[..., Awaitable[Any]]


def _chunks(text: str) -> list[str]:
    text = str(text or "").strip() or "(no response)"
    parts = [text[i : i + _MAX_MESSAGE] for i in range(0, len(text), _MAX_MESSAGE)]
    if len(parts) > _MAX_PARTS:
        parts = parts[:_MAX_PARTS]
        parts[-1] = parts[-1][: _MAX_MESSAGE - 40] + "\n… (answer cut — ask for the rest)"
    return parts


def _response_text(response: Any) -> str:
    if isinstance(response, dict):
        return str(response.get("text") or response.get("response") or response.get("content") or "")
    return str(response or "")


def _own_ids(payload: dict[str, Any]) -> frozenset[str]:
    """The app's own bot user ids, as Slack names them on each delivery."""
    return frozenset(
        str(a["user_id"])
        for a in payload.get("authorizations") or []
        if isinstance(a, dict) and a.get("is_bot") and a.get("user_id")
    )


def _strip_own_mention(text: str, own_ids: frozenset[str], *, mentioned: bool) -> str:
    """*text* without the mention of NAVIG itself. Other people stay named: "send it to
    <@UALICE>" must not reach the agent as "send it to". Without ``authorizations`` only
    the mention that opens an ``app_mention`` can be taken for ours."""
    if own_ids:
        ids = "|".join(re.escape(i) for i in sorted(own_ids))
        return re.sub(rf"<@(?:{ids})(?:\|[^>]*)?>\s*", "", text).strip()
    return (_LEADING_MENTION.sub("", text, count=1) if mentioned else text).strip()


def _allowed_users(raw: Any) -> frozenset[str]:
    if isinstance(raw, str):
        raw = raw.split(",")
    return frozenset(str(u).strip() for u in (raw or []) if str(u).strip())


class SlackChannel:
    """Socket Mode lifecycle + Slack ⇄ NAVIG translation."""

    def __init__(
        self,
        bot_token: str,
        app_token: str,
        allowed_users: frozenset[str],
        message_handler: MessageHandler | None,
        *,
        session_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._bot_token = bot_token
        self._app_token = app_token
        self.allowed_users = allowed_users
        self.message_handler = message_handler
        self._session_factory = session_factory
        self._task: asyncio.Task | None = None
        self._session: Any = None
        self._stopping = False
        self._seen: OrderedDict[str, None] = OrderedDict()

    # ── lifecycle ───────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name="slack-socket-mode")

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _new_session(self) -> Any:
        if self._session_factory is not None:
            return self._session_factory()
        import aiohttp  # noqa: PLC0415

        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))

    async def _run(self) -> None:
        attempt = 0
        self._session = self._new_session()
        while not self._stopping:
            try:
                url = await self._open_connection()
                attempt = 0
                await self._consume(url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad connection must not end the channel
                logger.warning("Slack: connection lost (%s) — reconnecting", exc)
            if self._stopping:
                break
            await asyncio.sleep(_RECONNECT_S[min(attempt, len(_RECONNECT_S) - 1)])
            attempt += 1

    async def _open_connection(self) -> str:
        async with self._session.post(
            f"{_API}/apps.connections.open",
            headers={"Authorization": f"Bearer {self._app_token}"},
        ) as resp:
            data = await resp.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"apps.connections.open: {data.get('error', 'unknown error')}")
        return str(data["url"])

    async def _consume(self, url: str) -> None:
        import aiohttp  # noqa: PLC0415

        async with self._session.ws_connect(url, heartbeat=30) as ws:
            logger.info("Slack: connected (Socket Mode)")
            async for msg in ws:
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    return
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    envelope = json.loads(msg.data)
                except (TypeError, ValueError):
                    continue
                if await self.handle_envelope(envelope, ws.send_json) == "reconnect":
                    return

    # ── envelopes ───────────────────────────────────────────────────────────

    async def handle_envelope(self, envelope: dict[str, Any], send_json: Callable[[dict], Awaitable[Any]]) -> str:
        """Ack *envelope*, and answer it when it is a message for NAVIG. Returns what happened."""
        kind = envelope.get("type")
        if kind == "disconnect":
            return "reconnect"
        envelope_id = envelope.get("envelope_id")
        if envelope_id:
            await send_json({"envelope_id": envelope_id})
        if kind != "events_api":
            return "ignored"
        payload = envelope.get("payload") or {}
        event = payload.get("event") or {}
        if not self._is_for_us(event):
            return "ignored"
        user = str(event.get("user") or "")
        if user not in self.allowed_users:
            logger.info("Slack: message from %s ignored — not in slack.allowed_users", user or "unknown")
            return "refused"
        key = str(event.get("client_msg_id") or event.get("ts") or "")
        if key in self._seen:
            return "duplicate"  # a retried envelope, or the DM copy of a mention
        self._seen[key] = None
        while len(self._seen) > 512:
            self._seen.popitem(last=False)
        # GC-safe: a bare create_task can be collected mid-answer.
        from navig.core.background import spawn  # noqa: PLC0415

        spawn(self._answer(event, _own_ids(payload)), name="slack-answer")
        return "answering"

    @staticmethod
    def _is_for_us(event: dict[str, Any]) -> bool:
        if event.get("bot_id") or event.get("subtype"):
            return False  # our own replies, edits, joins
        if event.get("type") == "app_mention":
            return True
        return event.get("type") == "message" and event.get("channel_type") == "im"

    async def _answer(self, event: dict[str, Any], own_ids: frozenset[str] = frozenset()) -> None:
        text = _strip_own_mention(
            str(event.get("text") or ""), own_ids, mentioned=event.get("type") == "app_mention"
        )
        channel = str(event.get("channel") or "")
        thread = event.get("thread_ts") or event.get("ts")
        if not text or not channel:
            return
        meta = {"channel_id": channel, "thread_ts": thread, "dm": event.get("channel_type") == "im"}
        if not meta["dm"]:
            # The router keys a session by user unless it gets a group_id: without one a reply
            # in a shared channel would draw on the operator's private DM history, and separate
            # threads would share one conversation. "/" because session keys split on ":".
            meta["group_id"] = f"{channel}/{thread}"
        try:
            if self.message_handler is None:
                reply = "The NAVIG agent is not available right now."
            else:
                reply = _response_text(
                    await self.message_handler("slack", str(event.get("user")), text, meta, allow_cli=False)
                )
        except Exception as exc:  # noqa: BLE001
            logger.error("Slack: agent call failed: %s", exc)
            reply = "⚠ The agent hit an error — check `navig doctor`."
        for part in _chunks(reply):
            if not await self._post(channel, part, thread):
                return

    async def _post(self, channel: str, text: str, thread_ts: Any) -> bool:
        body = {"channel": channel, "text": text}
        if thread_ts:
            body["thread_ts"] = thread_ts
        try:
            async with self._session.post(
                f"{_API}/chat.postMessage",
                headers={"Authorization": f"Bearer {self._bot_token}"},
                json=body,
            ) as resp:
                data = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Slack: reply failed: %s", exc)
            return False
        if not data.get("ok"):
            logger.warning("Slack: reply refused: %s", data.get("error", "unknown error"))
            return False
        return True


def create_slack_channel(message_handler: MessageHandler | None) -> SlackChannel | None:
    """Build the channel from vault + config, or None (reason logged) when it should not run."""
    from navig.config import get_config_manager  # noqa: PLC0415
    from navig.core.coerce import coerce_bool  # noqa: PLC0415

    cm = get_config_manager()
    if not coerce_bool(cm.get("slack.enabled"), default=False):
        return None
    from navig.vault.federation_client import resolve  # noqa: PLC0415

    try:
        bot_token, app_token = resolve(_BOT_REF), resolve(_APP_REF)
    except Exception:  # noqa: BLE001 — KeyError or a locked vault
        logger.warning("Slack not started: store %s and %s in the vault", _BOT_REF, _APP_REF)
        return None
    users = _allowed_users(cm.get("slack.allowed_users"))
    if not users:
        logger.info("Slack: no slack.allowed_users — connected, but the agent answers nobody")
    return SlackChannel(bot_token, app_token, users, message_handler)
