"""
Telegram Channel Adapter for NAVIG Gateway

Provides integration with Telegram Bot API for:
- Receiving messages from users
- Sending responses back
- Handling commands
- Supporting inline keyboards
- Session isolation per user/group
- Mention gating for groups
"""

import asyncio
import contextvars
import hmac
import html
import inspect
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple

from navig.core.background import spawn
from navig.core.coerce import coerce_id_rejects, coerce_id_set
from navig.core.i18n import t as _tr
from navig.gateway.dedupe import UpdateDedupe
from navig.providers.bridge_grid_reader import (
    BRIDGE_DEFAULT_PORT,  # noqa: F401  # re-exported; bridge port constant
)

# Lazy imports
aiohttp = None
try:
    import aiohttp
except ImportError:
    pass  # optional dependency not installed; feature disabled

# Inline keyboard system
try:
    from navig.gateway.channels.telegram_keyboards import (  # noqa: F401
        CallbackHandler,
        ResponseKeyboardBuilder,
        _settings_header_text,
        build_settings_keyboard,
        get_callback_store,
    )

    HAS_KEYBOARDS = True
except ImportError:
    HAS_KEYBOARDS = False

# Session management
try:
    from navig.gateway.channels.telegram_sessions import (
        MentionGate,  # noqa: F401
        SessionManager,  # noqa: F401
        get_mention_gate,
        get_session_manager,
    )

    HAS_SESSIONS = True
except ImportError:
    HAS_SESSIONS = False

# Message templates
try:
    from navig.gateway.channels.telegram_templates import enforce_response_limits

    HAS_TEMPLATES = True
except ImportError:
    HAS_TEMPLATES = False

# Decoy responder for unauthorized users
try:
    from navig.gateway.decoy_responder import generate as generate_decoy

    HAS_DECOY = True
except ImportError:
    HAS_DECOY = False

# Cinematic pipeline renderer
try:
    from navig.gateway.channels.telegram_renderer import StatusRenderer

    HAS_RENDERER = True
except ImportError:
    HAS_RENDERER = False

# Deep-path live progress line + debug X-ray renderer (StatusEvent consumer).
try:
    from navig.gateway.channels.telegram_progress import TelegramProgressRenderer

    HAS_PROGRESS = True
except ImportError:
    HAS_PROGRESS = False

# Mode classifier
try:
    from navig.gateway.channels.telegram_mode_classifier import (  # noqa: F401
        DEPTH_CONFIDENCE_THRESHOLD,
        _has_entity_signal,
        _match_system_intent,
        classify_depth,
        classify_mode,
        extract_url,
        mode_to_llm_tier,
        select_tools_for_text,
    )

    HAS_CLASSIFIER = True
except ImportError:
    HAS_CLASSIFIER = False

# Voice STT/TTS pipeline
try:
    from navig.voice.stt import STT as _STT
    from navig.voice.stt import STTConfig as _STTConfig
    from navig.voice.stt import STTProvider as _STTProvider
    from navig.voice.tts import TTS as _TTS
    from navig.voice.tts import TTSConfig as _TTSConfig

    # `_TTSProvider` is the only name here ruff calls unused, and it is deliberate: this
    # block is an AVAILABILITY PROBE, not a use site. Importing every name the voice stack
    # exposes is what proves it is installed and importable — the result is `HAS_VOICE`,
    # which the channel branches on. Deleting it would narrow the probe to whatever happens
    # to be referenced later.
    from navig.voice.tts import TTSProvider as _TTSProvider  # noqa: F401

    HAS_VOICE = True
except ImportError:
    HAS_VOICE = False

# Emoji reactions were removed as an action trigger (they were never delivered in
# business chats and the old reaction mixin was never bound to the channel).
# Actions are now triggered by REPLY keywords — see navig.telegram.reply_actions.

# Inline mode — @botname query in any chat
try:
    from navig.gateway.channels.telegram_inline import (
        TelegramInlineMixin as _TelegramInlineMixin,  # noqa: F401
    )

    HAS_INLINE = True
except ImportError:
    HAS_INLINE = False

# Smart reply — auto-convert list responses to native checklists
try:
    from navig.gateway.channels.telegram_checklist import (
        TelegramChecklistMixin as _TelegramChecklistMixin,  # noqa: F401
    )

    HAS_CHECKLIST = True
except ImportError:
    HAS_CHECKLIST = False

# Forum topic auto-router — route to supergroup topics
try:
    from navig.gateway.channels.telegram_forum import (
        TelegramForumMixin as _TelegramForumMixin,  # noqa: F401
    )

    HAS_FORUM = True
except ImportError:
    HAS_FORUM = False

logger = logging.getLogger(__name__)

# Forum topic routing. Set once per slash command by _process_update, read by _api_call, which
# injects it as ``message_thread_id`` on every send-family method that did not set its own.
# ONE injection point rather than a parameter threaded through every send surface: handlers
# call send_message / send_photo / send_document / sendChecklist from dozens of sites and
# would each have needed the thread carried by hand. Reset to None at the top of every
# message so nothing leaks from one update into the next.
_FORUM_THREAD: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "navig_telegram_forum_thread", default=None
)

# Why the most recent `_api_call` in THIS task was refused ("" on success). A
# ContextVar rather than an attribute: `_api_call` awaits after deciding, so a
# concurrent task could overwrite a shared attribute before the caller reads it.
_LAST_API_ERROR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "navig_telegram_last_api_error", default=""
)


from navig.telegram.config import require_auth_enabled


def _is_entity_parse_error(description: str) -> bool:
    """True only when Telegram refused the TEXT's markup.

    The "resend without parse_mode" fallback is right for exactly this case. For
    any other refusal — above all ``message is not modified`` on an identical
    re-render — the plain resend is no longer identical (the tags are now
    literal characters), so Telegram ACCEPTS it and the card is rewritten with
    its ``<b>``/``<code>`` tags showing. That is what "🔄 Refresh" on /status did.
    """
    d = description.lower()
    return "can't parse entities" in d or "can't find end of the entity" in d


class PartialDelivery(dict):
    """A long send that delivered a prefix and then had a part rejected.

    FALSY, so ``if not sent`` still reads it as "not fully delivered", but NOT ``None``
    (None means nothing went out, so a retry is safe). A caller that retries must check
    ``.partial`` first: resending the whole body would duplicate the delivered prefix.
    Carries the last delivered part's result plus ``delivered`` / ``total`` counts.
    """

    partial = True

    def __bool__(self) -> bool:
        return False


def _voice_extension_on() -> bool:
    """The Voice notes extension switch (STT and TTS both). Fails open."""
    try:
        from navig.gateway.channels.telegram_extensions import is_enabled

        return is_enabled("voice")
    except Exception:  # noqa: BLE001
        logger.debug("voice extension state unreadable", exc_info=True)
        return True


def _webhook_origin(url: str) -> str:
    """``scheme://host[:port]`` of a webhook URL — safe to log.

    A webhook registered by another integration may carry its secret in the path or
    query (navig's own voice bot builds token-bearing paths), and userinfo is a
    credential by definition, so only the origin ever reaches the log.
    """
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}" if parts.scheme and host else "<redacted>"
    except ValueError:
        return "<redacted>"


def _should_retry_without_markup() -> bool:
    """Whether the last refused call is worth resending with ``parse_mode`` stripped.

    Yes for a markup parse error. Yes, as before, when there is no Telegram
    verdict at all (timeout / transport error: ``""``), so the resend still acts
    as the one retry it always was. No for any other definite refusal: the plain
    resend cannot fix it, and when it does land it lands with raw tags.
    """
    desc = _LAST_API_ERROR.get()
    return not desc or _is_entity_parse_error(desc)
_THREADED_SEND_METHODS = frozenset({
    "sendMessage", "sendPhoto", "sendDocument", "sendAudio", "sendVoice", "sendVideo",
    "sendAnimation", "sendChecklist", "sendMediaGroup", "sendSticker", "sendPoll",
})

# ---------------------------------------------------------------------------
# Module-level retry / timing constants
# ---------------------------------------------------------------------------
_API_CALL_MAX_RETRIES: int = 3       # Telegram API: max retries on HTTP 429
_REMINDER_MAX_RETRIES: int = 3       # Reminder poller: max delivery attempts
_REMINDER_RETRY_DELAY_SEC: int = 60  # Reminder poller: backoff seconds per retry
_TALK_SLOW_LOG_MS: int = 2500        # TALK mode: warn when end-to-end latency exceeds this
# sendAudio's multipart MIME, by filename extension (unknown → audio/mpeg).
_AUDIO_CONTENT_TYPES: dict[str, str] = {
    "m4a": "audio/mp4", "mp4": "audio/mp4", "aac": "audio/aac", "mp3": "audio/mpeg",
    "ogg": "audio/ogg", "opus": "audio/ogg", "webm": "audio/webm",
}


def _tidy_note(result: Any) -> None:
    """Hand a sent Message to the daily chat tidy ledger (ids only; never raises)."""
    from navig.telegram import chat_tidy

    chat_tidy.note(result)


#: A rich body that already carries its buttons (see ``Card.rich_html``).
_BUTTON_ROW_TAG = "<tg-button-row"


def _body_has_buttons(html: str | None) -> bool:
    """Whether a rich body draws its own buttons.

    ``<tg-button-row>`` renders clickable buttons inside the bubble, so pairing
    it with a ``reply_markup`` keyboard would draw the same actions twice: once
    styled in the card, once grey underneath it.
    """
    return bool(html) and _BUTTON_ROW_TAG in html


def _mark_raw_user_message(metadata: dict, text: str) -> None:
    """Record the operator's own words for the conversation store.

    The model-visible turn is deliberately enriched (web context, formatting
    instructions, the explore suffix) so the cached system prompt stays stable.
    That enrichment is NOT the user's message: before 2026-10-22 it was appended
    to the turn that got persisted, so every later turn replayed system
    instructions as if the operator had written them — the reply that described
    "injected skill instructions and diagnostic context" was reading its own
    enrichment back (incident 2026-10-22, history rows 18/20).
    """
    if text and not metadata.get("raw_user_message"):
        metadata["raw_user_message"] = text


def _orphan_progress_id(progress: Any, finalized_ph_id: int | None) -> int | None:
    """The progress bubble's id when it did NOT become the answer — an orphan
    to delete. ``None`` when there is no bubble or it was reused as the answer.

    Measured 2026-10: the deep path renders a "💭 Thinking…" progress bubble;
    when streaming also created its own placeholder, the stream bubble was
    finalized into the reply and the progress bubble was neither reused
    (telegram.py only reuses it when ``_ph_id is None``) nor deleted — leaving
    "💭 Thinking…" stuck forever above every deep answer. This is the one
    decision that cleanup hangs on, so it is a pure function of the two ids.
    """
    pid = getattr(progress, "message_id", None)
    if pid is None or pid == finalized_ph_id:
        return None
    return int(pid)


def _strip_disabled_buttons(data: dict | None) -> dict | None:
    """Remove buttons belonging to switched-off extensions from one API payload.

    THE single place menus are filtered. Applied in :meth:`TelegramChannel._api_call`,
    so it covers every keyboard the bot sends — sendMessage, editMessageText,
    editMessageReplyMarkup, sendPhoto, the cards built by a separate ``navig habit
    checkin`` process, and any keyboard a plugin adds later — without editing a
    single keyboard builder. Filtering at the twelve build sites instead would
    guard the paths we remembered and miss the one we didn't; this guards the
    surface.

    Best-effort and non-destructive: any failure returns the payload untouched.
    A cosmetic filter must never cost the operator a message.
    """
    if not isinstance(data, dict) or "reply_markup" not in data:
        return data
    try:
        from navig.gateway.channels.telegram_extensions import filter_keyboard

        markup = data["reply_markup"]
        filtered = filter_keyboard(markup)
        if filtered is markup:
            return data
        out = dict(data)
        if filtered is None:
            if "message_id" in out or "inline_message_id" in out:
                # An EDIT that omits reply_markup keeps the message's existing
                # keyboard -- the disabled buttons would stay. Clear it explicitly.
                out["reply_markup"] = {"inline_keyboard": []}
            else:
                # Every button was stripped. Drop the key entirely rather than send
                # an empty inline_keyboard, which renders as a dead strip.
                out.pop("reply_markup", None)
        else:
            out["reply_markup"] = filtered
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("keyboard extension filter skipped: %s", exc)
        return data


def _settle_reminder(
    store: "Any", reminder_id: int, delivered: bool, retry_count: int, chat_id: "Any", msg: str
) -> None:
    """Record the outcome of ONE reminder-delivery attempt.

    Delivered → complete it. Not delivered → reschedule a retry (``remind_at`` forward) until
    the retry budget is spent, then fail. Shared by the Telegram and the secondary-channel
    (deck/email/…) delivery paths so a NON-Telegram reminder gets the same retry protection —
    previously the non-Telegram path completed the reminder unconditionally, silently losing it
    when the channel failed.
    """
    if not reminder_id:
        return
    if delivered:
        store.complete_reminder(reminder_id)
    elif retry_count >= _REMINDER_MAX_RETRIES:
        store.fail_reminder(reminder_id)
        logger.warning(
            "Reminder id=%s permanently failed after %d retries (chat_id=%s, msg=%r)",
            reminder_id,
            retry_count,
            chat_id,
            msg[:60],
        )
    else:
        store.increment_reminder_retry(reminder_id, _REMINDER_RETRY_DELAY_SEC)
        logger.debug(
            "Reminder id=%s delivery failed (retry %d/%d), rescheduled +%ds",
            reminder_id,
            retry_count + 1,
            _REMINDER_MAX_RETRIES,
            _REMINDER_RETRY_DELAY_SEC,
        )

# ---------------------------------------------------------------------------
# Reasoning-mode live progress phases
# Each entry: (sleep_seconds_before_showing_this_phase, display_label)
# All user-visible strings live here — single source of truth, never inline.
# ---------------------------------------------------------------------------
# Appended to REASON-mode LLM prompts so the model returns contextual explore
# questions inline.  Stripped from display; surfaced as inline keyboard buttons.
_EXPLORE_SUFFIX: str = (
    "\n\n\u26a0\ufe0f MANDATORY \u2014 your response MUST end with this line, "
    "formatted exactly as shown (replace the placeholders):\n"
    "EXPLORE_Q: [item 1] | [item 2] | [item 3] | [item 4] | [item 5]\n"
    "Requirements: exactly 5 items. Each item is a short follow-up question OR an action "
    "prompt (e.g. \"List all films by this director\", \"Compare with similar works\"). "
    "Each item \u22648 words, separated by ` | `, no period at end, no text after this line. "
    "Omitting this line or writing fewer than 5 items is an error."
)

# Injected when a query needs live web grounding but the web lookup returned nothing
# (search failed, rate-limited, or empty). Tells the model to admit the gap in one
# line instead of confabulating \u2014 the failure the "Not much on X here" reply showed.
# Script-neutral: the model still answers in the user's language.
_NO_WEB_GROUNDING_HINT: str = (
    "\n\n[Grounding note] A live web search for this just returned no results. "
    "If you do not have reliable, specific knowledge about the named subject, say so "
    "plainly in one short line and offer to try the search again \u2014 do NOT invent "
    "facts, history, numbers, dates, or details."
)

# Appended to deep (research-tier) Telegram prompts so the model formats the answer
# using ONLY what this channel actually renders. md_to_html supports exactly these;
# tables and headings do NOT exist in Telegram \u2014 asking for them produces broken
# output. This is why deep answers look like a rich card instead of a wall of text.
_TELEGRAM_FORMAT_HINT: str = (
    "\n\n[Formatting] You are replying on Telegram, which renders Markdown as rich "
    "text. Use it to make the answer scannable: **bold** for the subject and key "
    "facts, *italics* for nuance, `code` for exact values/commands, fenced ``` blocks "
    "for code, > blockquotes for a quote or a definition (start a line with >! to make "
    "a long quote collapsible), bullet lists, and [text](url) links to sources. Do NOT "
    "use tables or # headings \u2014 Telegram cannot render them; use a bold line instead. "
    "Lead with the direct answer, then the supporting detail. Keep it as long as the "
    "question genuinely needs and no longer."
)


@dataclass
class TelegramMessage:
    """A message from Telegram."""

    chat_id: int
    user_id: int
    username: str
    text: str
    message_id: int
    is_group: bool = False
    reply_to_message_id: int | None = None
    timestamp: datetime = field(default_factory=datetime.now)

    def to_metadata(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "user_id": self.user_id,
            "username": self.username,
            "message_id": self.message_id,
            "is_group": self.is_group,
            "reply_to": self.reply_to_message_id,
        }


class PhotoVisionResult(NamedTuple):
    """What a photo analysis produced: local OCR text and/or a vision description.

    The chat bubble gets an HTML-escaped 700-char snippet of this; the AGENT gets
    a fuller plain-text rendering via ``_compose_photo_context_block`` — without
    it the model never sees the OCR at all (it exists only in the outgoing
    bubble) and answerably cannot know what the photo said.
    """

    ocr_text: str | None
    description: str | None


#: Cap on OCR chars handed to the LLM. The bubble keeps its 700-char snippet;
#: the agent gets more because the decisive date can sit far down a billing
#: page — but 4000 (≈1k tokens) bounds the prompt cost of a photo turn.
_PHOTO_OCR_AGENT_CHARS = 4000

#: Synthetic `text` for a photo sent with NO caption — what lets the bare-photo
#: branch fall through to the normal pipeline (auth → mention gate → dispatch).
#: Deliberately ≤2 words:
#:   * classify_mode() short-circuits 1-2-word messages to TALK (never ACT/CODE)
#:     and the NL intent gate
#:     (`word_count >= 3 or is_media_caption`) stays shut;
#:   * date-free, so appointments.maybe_capture can never fire;
#:   * not a reply-keyword and never starts with "/".
#: The OCR itself must NEVER go in `text` — it rides metadata["photo_context"].
_BARE_PHOTO_TEXT = "Photo attached"


# Extensions Telegram routes as a plain document rather than as `audio`. Which of the
# two you get is decided by the SENDING client, not by the file: an .mp3 attached from
# a desktop file picker commonly arrives as a document, and .wav essentially always
# does. Matching only `message["audio"]` therefore misses the exact case a user
# describes as "I sent it a wav".
_AUDIO_DOC_EXTS = (
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".opus",
    ".flac", ".wma", ".aiff", ".aif", ".alac",
)


def _audio_file_payload(message: dict) -> dict | None:
    """The audio payload to draw an action card for, or None if this isn't one.

    A voice NOTE is deliberately excluded: that is someone speaking to the bot, and it
    keeps its existing straight-to-STT path. This is for a file someone shares.
    """
    audio = message.get("audio")
    if audio:
        return audio
    doc = message.get("document")
    if not doc:
        return None
    mime = (doc.get("mime_type") or "").lower()
    name = (doc.get("file_name") or "").lower()
    # Trust either signal: some clients send a bare `application/octet-stream` for a
    # .wav, and some send audio/* with no filename at all.
    if mime.startswith("audio/") or name.endswith(_AUDIO_DOC_EXTS):
        return doc
    return None


def _command_output_language_directive() -> str:
    """The AI-rewrite prompt's language sentence. Never raises — falling back to
    plain text is this path's contract, and so is never breaking a send."""
    try:
        from navig.core.language import language_directive

        return language_directive("reply", "the same language as the command output above")
    except Exception:  # noqa: BLE001
        return "Write the reply in the same language as the command output above."


#: How long a poller sleeps between checks while a webhook is registered for
#: the bot. Telegram refuses getUpdates for as long as the webhook exists, so
#: polling in that state is a guaranteed 409 — the poller parks and asks again
#: at this interval instead. See ``_poll_updates``.
_WEBHOOK_RECHECK_S = 10 * 60.0


class TelegramChannel:
    """
    Telegram Bot API channel adapter.

    Features:
    - Long polling for messages
    - Webhook support (optional)
    - Message sending with markdown
    - Inline keyboards
    - Command handling
    """

    _NAV_ROOT_SCREEN = "main"

    @property
    def _NL_DOMAIN_HINTS(self) -> dict[str, str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_DOMAIN_HINTS

    @property
    def _NL_SWITCH_VERBS(self) -> set[str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_SWITCH_VERBS

    @property
    def _NL_INTAKE_VERBS(self) -> set[str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_INTAKE_VERBS

    @property
    def _NL_COMMAND_TRIGGERS(self) -> set[str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_COMMAND_TRIGGERS

    @property
    def _NL_AMBIGUOUS_COMMANDS(self) -> set[str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_AMBIGUOUS_COMMANDS

    @property
    def _NL_RISKY_COMMANDS(self) -> set[str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_RISKY_COMMANDS

    @property
    def _NL_REQUIRED_ARGS_COMMANDS(self) -> set[str]:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._NL_REQUIRED_ARGS_COMMANDS
    def __init__(
        self,
        bot_token: str,
        allowed_users: list[int] | None = None,
        allowed_groups: list[int] | None = None,
        on_message: Callable | None = None,
        on_approval_response: (
            Callable[[int, bool, str | None], Awaitable[tuple[bool, str]]] | None
        ) = None,
        enable_notifications: bool = True,
        require_auth: bool = True,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
    ):
        self.bot_token = bot_token
        self.base_url = f"https://api.telegram.org/bot{bot_token}"
        # coerce_id_set, not set(): these come from config, where the operator can
        # only write strings. `allowed_users: ["12345"]` produced {'12345'} and the
        # int id from the Telegram API never matched — the bot ignored its own owner
        # while the config plainly listed them. Empty here means DENY ALL (see
        # _is_user_authorized), so the "was it configured" flag is not needed.
        self.allowed_users, _ = coerce_id_set(allowed_users)
        self.allowed_groups, _ = coerce_id_set(allowed_groups)
        for label, raw in (("allowed_users", allowed_users), ("allowed_groups", allowed_groups)):
            rejected = coerce_id_rejects(raw)
            if rejected:
                logger.error(
                    "telegram %s: ignoring unparseable entr%s (%s) — those users will "
                    "NOT reach the bot. Telegram ids are integers.",
                    label,
                    "y" if len(rejected) == 1 else "ies",
                    ", ".join(rejected),
                )
        self.on_message = on_message
        self.on_approval_response = on_approval_response
        self.enable_notifications = enable_notifications
        # Every construction site passes the raw config value, and
        # `navig config set telegram.require_auth false` stores the STRING "false" —
        # truthy, so the operator's explicit "off" was silently ignored. Honour an
        # explicit off ("false"/"0"/"no"/"off"); anything else, including an
        # unreadable value, stays ON: a guess must never open the bot.
        # One rule with the CLI, the deck and the OS switch: empty/unset keeps
        # sign-in on, only an explicit off opens the bot (navig/telegram/config).
        self.require_auth = require_auth_enabled(require_auth)
        self.webhook_url = webhook_url
        self.webhook_secret = webhook_secret

        self._running = False
        self._session: aiohttp.ClientSession | None = None
        self._last_update_id = 0
        # Stamped with time.monotonic() on every received update; read by health
        # monitor to detect stale (connected-but-silent) channel state.
        # None = not yet started; health monitor skips None channels so the
        # process-uptime value of monotonic() doesn't trigger a false stale.
        self._last_event_at: float | None = None
        # Update-id idempotency for EVERY webhook delivery path (local route,
        # lighthouse uplink, bridge replay). Memory + disk — the lighthouse edge
        # 504s after its 30s budget while this pipeline runs 60s+, so Telegram's
        # retry of the same update_id arrives MID-PROCESSING; without this the
        # whole vision+agent block re-runs (the 3× OCR loop, 2026-10-13).
        self._update_dedupe = UpdateDedupe()
        # The boot greeting announces the brain coming online — it must fire once
        # per process, NOT on every channel (auto-)restart. The health monitor can
        # restart a channel internally; that is an operational event the operator
        # should not be greeted about. Survives stop()/start() (same instance is
        # reused by _restart_channel), so an auto-restart never re-greets.
        self._boot_announced = False
        self._poll_task: asyncio.Task | None = None
        self._reminder_task: asyncio.Task | None = None
        self._notifier = None
        self._use_webhook = bool(webhook_url)
        # True while the poller is PARKED because a webhook is registered elsewhere (the
        # Lighthouse edge delivers through the uplink). Silence is then the healthy
        # state, exactly as in webhook mode, so the health monitor must not restart the
        # channel for it. Read-only signal: never drives webhook set/delete.
        self._parked_on_webhook = False

        # Per-user model tier preference: {user_id: "small"|"big"|"coder_big"|""}
        self._user_model_prefs: dict[int, str] = {}
        # Users who have enabled debug mode via /trace debug on. Persisted so the
        # X-ray survives a daemon restart (it was an in-memory set, wiped every
        # restart — the operator had to re-enable it constantly).
        self._debug_users: set = self._load_debug_users()

        # Inline keyboard system
        self._kb_builder: ResponseKeyboardBuilder | None = None
        self._cb_handler: CallbackHandler | None = None
        if HAS_KEYBOARDS:
            self._kb_builder = ResponseKeyboardBuilder()
            self._cb_handler = CallbackHandler(self)

    @staticmethod
    def _is_group_chat_id(chat_id: int) -> bool:
        """Best-effort chat scope detector for Telegram IDs."""
        return chat_id < 0

    def _set_one_shot_noai(self, user_id: int) -> None:
        """Set one-shot no-AI mode for the next message only."""
        self._user_model_prefs[user_id] = "noai"

    def _set_user_tier_pref(
        self,
        chat_id: int,
        user_id: int,
        tier: str,
        *,
        is_group: bool | None = None,
        persist: bool = True,
    ) -> None:
        """Set persistent user tier preference in memory + session metadata."""
        valid = {"small", "big", "coder_big", ""}
        normalized = tier if tier in valid else ""

        if normalized:
            self._user_model_prefs[user_id] = normalized
        else:
            self._user_model_prefs.pop(user_id, None)

        if not persist or not HAS_SESSIONS:
            return

        try:
            sm = get_session_manager()
            sm.set_session_metadata(
                chat_id,
                user_id,
                "model_tier_pref",
                normalized or None,
                is_group=self._is_group_chat_id(chat_id) if is_group is None else is_group,
            )
        except Exception as e:
            logger.debug("Could not persist model tier preference: %s", e)

    def _get_user_tier_pref(
        self,
        chat_id: int,
        user_id: int,
        *,
        is_group: bool | None = None,
    ) -> str:
        """Get effective tier preference (one-shot memory first, then session)."""
        in_memory = self._user_model_prefs.get(user_id, "")
        if in_memory in {"small", "big", "coder_big", "noai"}:
            return in_memory

        if not HAS_SESSIONS:
            return ""

        try:
            sm = get_session_manager()
            persisted = sm.get_session_metadata(
                chat_id,
                user_id,
                "model_tier_pref",
                default="",
                is_group=self._is_group_chat_id(chat_id) if is_group is None else is_group,
            )
            if persisted in {"small", "big", "coder_big"}:
                self._user_model_prefs[user_id] = persisted
                return persisted
        except Exception as e:
            logger.debug("Could not read persisted model tier preference: %s", e)

        return ""

    # ── Access Control ─────────────────────────────────────────────
    def _is_user_authorized(self, user_id: int, chat_id: int, is_group: bool) -> bool:
        """Check if a user/chat is authorized to interact with the bot.

        Rules:
        - If ``require_auth`` is **False** → everyone is authorized (open mode).
        - If ``require_auth`` is **True** (default):
          - DM: user must be in ``allowed_users``. Empty list = deny all.
          - Group: chat must be in ``allowed_groups`` **or** user in ``allowed_users``.
        """
        if not self.require_auth:
            return True  # open mode — no restrictions

        if user_id in self.allowed_users:
            return True

        if is_group:
            return chat_id in self.allowed_groups

        # DM from unknown user — deny
        return False

    async def start(self):
        """Start the Telegram channel."""
        if aiohttp is None:
            logger.error("aiohttp not installed. Cannot start Telegram channel.")
            raise RuntimeError("aiohttp not installed; cannot start Telegram channel")

        # total must exceed the getUpdates long-poll timeout (30s) plus headroom
        # for connect + read + network jitter. 90s leaves a comfortable buffer so
        # we don't log spurious TimeoutErrors on every polling cycle.
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90, connect=10))

        # Get bot info — validate token before marking as running
        try:
            me = await self._api_call("getMe")
        except Exception as e:
            await self._session.close()
            self._session = None
            logger.error("Failed to connect to Telegram: %s", e)
            raise RuntimeError(f"Telegram connection failed: {e}") from e

        if not me:
            await self._session.close()
            self._session = None
            logger.error(
                "Telegram API connection failed (getMe returned no result). "
                "Possible causes: invalid TELEGRAM_BOT_TOKEN, network timeout, "
                "or Telegram servers unreachable."
            )
            raise RuntimeError(
                "Telegram API connection failed (getMe returned no result — "
                "check TELEGRAM_BOT_TOKEN or network connectivity)"
            )

        # Token is valid — stamp the health monitor clock so the startup grace
        # period is measured from actual start time, not from process boot.
        self._last_event_at = time.monotonic()

        # ONE DELIVERY MODE PER BRAIN — checked BEFORE this channel registers anything.
        # The incident: a client/workstation install kept running its own gateway, and
        # that gateway re-ran setWebhook on every start. Telegram delivers to exactly one
        # place, so the last boot won and the Brain silently lost the bot. A client
        # install must not own delivery at all; the Brain owns it, and a mode switch is a
        # recorded transition (`navig brain telegram polling|webhook`).
        from navig.brain import telegram_mode as _brain_tg

        _wanted_mode = _brain_tg.MODE_WEBHOOK if self._use_webhook else _brain_tg.MODE_POLLING
        try:
            _brain_tg.authorize_delivery_mode(_wanted_mode)
        except _brain_tg.TelegramModeRefused as exc:
            logger.error("Telegram delivery refused: %s", exc)
            try:
                from navig.core import incidents

                incidents.record(
                    incidents.BRAIN_OWNERSHIP_REFUSED,
                    service="telegram",
                    mode=_wanted_mode,
                    reason=str(exc),
                )
            except Exception:  # noqa: BLE001 — an observation must never break the observed
                pass
            await self._session.close()
            self._session = None
            raise RuntimeError(f"Telegram delivery refused: {exc}") from exc

        # Token is valid — mark running and complete setup
        self._running = True
        self._bot_username = me.get("username", "")
        logger.info("Telegram bot started: @%s", self._bot_username)

        # Auth status
        if self.require_auth:
            if self.allowed_users:
                logger.info("Auth ENFORCED: %d allowed users", len(self.allowed_users))
            else:
                logger.warning(
                    "Auth ENFORCED but allowed_users is EMPTY — all DMs will be blocked!"
                )
        else:
            logger.warning("Auth DISABLED (require_auth=false) — bot is open to everyone")

        # Start notifications if enabled
        if self.enable_notifications and self.allowed_users:
            await self._start_notifier()

        # Start polling or webhook
        if self._use_webhook:
            await self._setup_webhook()
        else:
            self._poll_task = asyncio.create_task(self._poll_updates())

        # Register slash commands + send boot messages in the background so
        # gateway startup is not blocked by Telegram API round-trips.
        async def _deferred_setup() -> None:
            # Small delay so the HTTP server is fully up before we hit the API.
            await asyncio.sleep(0.5)
            await self._register_commands()
            # Announce online ONCE per process. A health-monitor auto-restart (or
            # any other restart) reuses this same channel instance, so the flag
            # stays set and the operator is not greeted on every restart.
            if self._boot_announced:
                return
            self._boot_announced = True
            # …but "once per process" is the WRONG SCOPE, and the operator sees it:
            # the supervisor runs a gateway AND a telegram_worker, each building its
            # own NavigGateway and so its own channel, so every restart greeted them
            # TWICE (measured in their own chat: 19:10 ×2, 19:30 ×3 with the
            # engagement greeting). The claim to greet once has to be made where both
            # processes can see it, which is a file — an atomic create, so whichever
            # process gets there first is the one that speaks.
            from navig.boot_messages import boot_greeting_enabled, claim_boot_greeting

            if not boot_greeting_enabled():
                return
            if not claim_boot_greeting():
                logger.info("boot greeting already claimed by a sibling process — staying quiet")
                return
            try:
                from navig.boot_messages import restart_notice
                from navig.telegram import chat_tidy

                boot_msg = restart_notice()
                for user_id in self.allowed_users:
                    try:
                        with chat_tidy.routine("greeting"):
                            # Good to know, never worth a sound.
                            await self._api_call(
                                "sendMessage",
                                {"chat_id": user_id, "text": boot_msg, "disable_notification": True},
                            )
                    except Exception:  # noqa: BLE001
                        pass  # best-effort; failure is non-critical
            except Exception as exc:  # noqa: BLE001
                logger.warning("Deferred Telegram setup failed: %s", exc)

        spawn(_deferred_setup())  # GC-safe: a dropped task here means the bot never sets up

        # A deletion digest pending when the process stopped used to wait for the
        # NEXT deletion to re-arm it — hours on a quiet account, and the operator
        # restarts often. Safe to run in both supervisor processes: the flush
        # claims its window cross-process before sending.
        async def _resume_deletion_digest() -> None:
            try:
                from navig.telegram import deletions

                await deletions.resume_pending(self)
            except Exception as exc:  # noqa: BLE001 — never block channel start
                logger.debug("deletion digest resume skipped: %s", exc)

        spawn(_resume_deletion_digest())

        # Business-chat reminders ("напомни через 16 часов …") are hours long; a
        # restart in between must re-arm them. Both supervisor processes resume;
        # each reminder is claimed cross-process before it is posted.
        async def _resume_business_reminders() -> None:
            try:
                from navig.telegram import biz_reminders

                await biz_reminders.resume_pending(self)
            except Exception as exc:  # noqa: BLE001 — never block channel start
                logger.debug("business reminders resume skipped: %s", exc)

        spawn(_resume_business_reminders())

        # Proactively bind allowed Telegram users to this daemon on the broker
        # so the Mini App resolves by telegram_id WITHOUT the user needing to
        # send /start first. Retries a few times to let the cloud tunnel finish
        # registering (resolve/bind need the daemon's broker row to exist).
        # Idempotent: successful binds are cached, so retries are no-ops.
        async def _deferred_broker_bind() -> None:
            if not self.allowed_users:
                return
            from navig.gateway.channels.telegram_commands import (
                _maybe_bind_telegram_to_broker,
            )
            for delay in (3, 12, 30):
                await asyncio.sleep(delay)
                for uid in list(self.allowed_users):
                    try:
                        await _maybe_bind_telegram_to_broker(int(uid))
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("proactive broker bind(%s) retry: %r", uid, exc)

        spawn(_deferred_broker_bind())  # GC-safe (see _deferred_setup above)

        self._reminder_task = asyncio.create_task(self._poll_due_reminders())

    async def _start_notifier(self):
        """Start the notification system, REUSING an existing notifier.

        This channel is restarted **in place** by the health monitor
        (``NavigGateway._restart_channel`` → ``stop()`` then ``start()``), so the
        channel object survives — but this method used to replace ``self._notifier``
        with a brand-new object on every start. Anything holding a reference to the
        old one kept it forever, and the biggest holder is wired ONCE at gateway
        boot: ``_init_comms`` captures ``channel._notifier`` into a module-level
        global in ``navig.comms.dispatch``.

        After a single restart that global pointed at a notifier whose ``stop()``
        had already cancelled its scheduler loop. CRITICAL still went out (it sends
        inline) and NORMAL/LOW still flushed (their timer is created per batch), but
        **HIGH went into ``self.queue``, which only ``_scheduler_loop`` drains** — so
        it queued forever while ``send()`` returned True, meaning "accepted for
        delivery". Reusing the object also carries anything already queued across the
        restart instead of stranding it with the discarded notifier.

        A different default chat (``allowed_users`` changed) still gets a new
        notifier — that is a different destination, not the same one restarting.
        """
        try:
            from navig.gateway.notifications import TelegramNotifier

            # Use first allowed user as default notification target
            default_chat = list(self.allowed_users)[0] if self.allowed_users else None
            if not default_chat:
                return

            existing = self._notifier
            if existing is not None and getattr(existing, "chat_id", None) == default_chat:
                await existing.start()  # same object, fresh scheduler loop
            else:
                self._notifier = TelegramNotifier(self, default_chat)
                await self._notifier.start()
            logger.info("Telegram notifier started for chat %s", default_chat)
        except Exception:
            logger.exception("Failed to start notifier")

    async def stop(self, *, release_webhook: bool = True):
        """Stop the Telegram channel.

        ``release_webhook=False`` stops this process's delivery WITHOUT touching the
        bot's webhook registration. The webhook is shared state of the bot, not of this
        process: a gateway standing down after another machine took the Brain over
        must not delete the webhook the new Brain registered.
        """
        self._running = False

        # Stop notifier
        if self._notifier:
            try:
                await self._notifier.stop()
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        # Remove webhook if we set one (and it is still ours to remove)
        if self._use_webhook and release_webhook:
            try:
                await self._api_call("deleteWebhook")
                logger.info("Telegram webhook removed")
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        if self._reminder_task:
            self._reminder_task.cancel()
            try:
                await self._reminder_task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        if self._session:
            await self._session.close()
        self._session = None
        # Reset health clock so that if this channel is restarted, the health
        # monitor skips it until the new start() stamps a real timestamp.
        self._last_event_at = None

    async def _api_call(
        self, method: str, data: dict | None = None, *, _retry_count: int = 0
    ) -> dict | None:
        """Make an API call to Telegram with rate limit handling."""
        _LAST_API_ERROR.set("")
        if not self._session:
            return None

        url = f"{self.base_url}/{method}"
        data = _strip_disabled_buttons(data)

        # Forum routing: an explicit message_thread_id always wins; otherwise the thread
        # resolved for the current slash command (if any) is applied here, once, for every
        # send surface. See _FORUM_THREAD.
        thread = _FORUM_THREAD.get()
        if thread is not None and method in _THREADED_SEND_METHODS:
            data = dict(data or {})
            data.setdefault("message_thread_id", thread)

        try:
            async with self._session.post(url, json=data or {}) as resp:
                # Handle rate limiting (HTTP 429)
                if resp.status == 429:
                    if _retry_count >= _API_CALL_MAX_RETRIES:
                        logger.error(
                            "Telegram API rate limited after %d retries: %s",
                            _API_CALL_MAX_RETRIES,
                            method,
                        )
                        # A definite verdict, not a transport failure: an empty error
                        # would tell the callers to resend without parse_mode, and a
                        # resend that lands once the limit clears shows raw HTML tags.
                        _LAST_API_ERROR.set("Too Many Requests: retry budget exhausted")
                        return None
                    # Get retry_after from response or use exponential backoff
                    retry_after = 1
                    try:
                        err_body = await resp.json()
                        retry_after = int(err_body.get("parameters", {}).get("retry_after", 1))
                    except Exception:
                        retry_after = 2**_retry_count  # exponential backoff
                    logger.warning(
                        "Telegram API rate limited on %s — retry %d/%d in %ds",
                        method,
                        _retry_count + 1,
                        _API_CALL_MAX_RETRIES,
                        retry_after,
                    )
                    await asyncio.sleep(retry_after)
                    return await self._api_call(method, data, _retry_count=_retry_count + 1)

                result = await resp.json()
                if result.get("ok"):
                    if method.startswith("send"):
                        _tidy_note(result.get("result"))
                    return result.get("result")
                else:
                    description: str = result.get("description") or ""
                    _LAST_API_ERROR.set(description)
                    # Stale callback-query acknowledgements are expected after a
                    # restart (Telegram's 30-second window has already elapsed for
                    # queued button-press events).  Log at DEBUG to avoid filling
                    # the console with false alarm ERRORs.
                    _desc_l = description.lower()

                    # A reply target Telegram can't find (the message was deleted, or
                    # isn't repliable in this context — e.g. a business chat where a
                    # TikTok/music enrichment card threads onto the shared message) must
                    # NOT drop the whole send. Resend once WITHOUT the reply parameters
                    # so the content still lands as a plain message — the same graceful
                    # degradation _send_into_business_chat gets from
                    # allow_sending_without_reply, applied to every _api_call reply path.
                    # Not gated on _retry_count: that counter is the 429 budget, and a
                    # send that was rate-limited three times must still fall back. The
                    # stripped payload has no reply keys, so this recurses at most once.
                    if (
                        isinstance(data, dict)
                        and ("reply_to_message_id" in data or "reply_parameters" in data)
                        and (
                            "message to be replied not found" in _desc_l
                            or "message to reply not found" in _desc_l
                            or "reply message not found" in _desc_l
                        )
                    ):
                        stripped = {
                            k: v
                            for k, v in data.items()
                            if k not in ("reply_to_message_id", "reply_parameters")
                        }
                        logger.debug(
                            "Telegram: reply target not found on %s — resending "
                            "without reply-to",
                            method,
                        )
                        return await self._api_call(
                            method, stripped, _retry_count=_retry_count + 1
                        )

                    _benign_edit = (
                        "message is not modified" in _desc_l
                        or "message to edit not found" in _desc_l
                        or "message can't be edited" in _desc_l
                        or "message_id_invalid" in _desc_l
                    )
                    if method == "answerCallbackQuery" and (
                        "query is too old" in description
                        or "query ID is invalid" in description
                    ):
                        logger.debug(
                            "Telegram: stale callback query (expected on restart): %s",
                            description,
                        )
                    elif _benign_edit:
                        # Streaming edits race against their own debounce: editing a
                        # message to content it already holds (or one Telegram has
                        # since dropped) is expected and harmless. Demote so the
                        # progressive-edit path doesn't spam ERRORs.
                        logger.debug("Telegram edit no-op (expected): %s", description)
                    else:
                        logger.error("Telegram API error: %s", description)
                    return None
        except asyncio.TimeoutError:
            # getUpdates is a long-poll: a timeout just means "no messages arrived
            # in the long-poll window" or Telegram took a moment to respond.
            # The next poll cycle resumes cleanly from _last_update_id + 1, so
            # this is expected noise — demote to DEBUG. All other methods are
            # genuine errors worth surfacing.
            if method == "getUpdates":
                logger.debug("Telegram getUpdates timed out — resuming on next poll")
            else:
                logger.error("Telegram API call timed out: %s", method)
            return None
        except Exception as e:
            logger.error("Telegram API call failed: %s", e)
            return None

    async def _registered_webhook_url(self) -> str | None:
        """The webhook URL Telegram currently holds for this bot, or ``None``.

        ``None`` also covers "could not ask" — a network outage makes
        getWebhookInfo fail exactly like getUpdates does, and in that case the
        caller must keep backing off rather than park, because nothing is known.
        """
        info = await self._api_call("getWebhookInfo", {})
        if not isinstance(info, dict):
            return None
        url = info.get("url")
        return url if isinstance(url, str) and url else None

    async def _poll_updates(self):
        """Long-poll for updates from Telegram."""
        from navig.retry_policy import TELEGRAM_POLLING

        # _api_call swallows EVERY failure and returns None — a fast 409 Conflict (a second
        # poller on this token), a 401 (token revoked mid-run), or a connection-refused/DNS
        # error all return in milliseconds, NOT after the 30s long-poll. Without a pause on
        # the None path the loop re-issues getUpdates immediately → 100% CPU hot-spin plus one
        # ERROR log per iteration until the fault clears. So back off (5s → … → 5min) and reset
        # on the next good poll. The empty-poll ([]) path is naturally paced by Telegram holding
        # the request server-side for `timeout`, so it never spins and is unaffected.
        fail_attempts = 0
        while self._running:
            try:
                from navig.telegram.updates import ALLOWED_UPDATES

                updates = await self._api_call(
                    "getUpdates",
                    {
                        "offset": self._last_update_id + 1,
                        "timeout": 30,
                        "allowed_updates": ALLOWED_UPDATES,
                    },
                )

                if updates is None:
                    fail_attempts += 1
                    # ⚠ Not every failure is transient. A 409 Conflict means a
                    # webhook is registered for this token, and Telegram will
                    # refuse getUpdates for exactly as long as it stays
                    # registered — so the backoff below can never succeed; it
                    # only fixes the error rate at one per ceiling, forever.
                    # Measured on the operator's machine: ~300 ERRORs a day
                    # for eight days, from a channel that delivered nothing
                    # while the webhook path delivered everything.
                    #
                    # `_api_call` swallows the status, so ask Telegram which
                    # case this is — on the first failure of a streak and
                    # then every third, so a webhook registered mid-outage is
                    # still noticed without doubling traffic during one.
                    if fail_attempts % 3 == 1:
                        url = await self._registered_webhook_url()
                        if url:
                            logger.info(
                                "Telegram webhook is registered (%s), so this "
                                "process will not poll — updates arrive through "
                                "the webhook. Re-checking every %ds.",
                                _webhook_origin(url),
                                int(_WEBHOOK_RECHECK_S),
                            )
                            # PARK. Only the probe runs in here — getUpdates is
                            # not touched again until the webhook is gone,
                            # because every such call is a guaranteed 409.
                            # (The first draft `continue`d to the top of the
                            # loop after one sleep, which re-issued getUpdates
                            # once per park: the test caught it.)
                            self._parked_on_webhook = True
                            try:
                                while self._running and url:
                                    await asyncio.sleep(_WEBHOOK_RECHECK_S)
                                    url = await self._registered_webhook_url()
                            finally:
                                self._parked_on_webhook = False
                            if not self._running:
                                break
                            logger.info("Telegram webhook is gone; resuming polling.")
                            fail_attempts = 0
                            continue
                    await asyncio.sleep(TELEGRAM_POLLING.delay_s(fail_attempts - 1))
                    continue
                fail_attempts = 0

                # Stamp on every successful poll (including empty responses) so
                # the health monitor does not flag an idle-but-connected bot as
                # stale merely because no messages have arrived recently.
                self._last_event_at = time.monotonic()
                if updates:
                    for update in updates:
                        self._last_update_id = update["update_id"]
                        await self._run_update_with_turn(update)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Polling error: %s", e)
                await asyncio.sleep(5)

    async def _poll_due_reminders(self):
        """Deliver due reminders from RuntimeStore in the background."""
        poll_interval_sec = 15
        try:
            from navig.config import get_config_manager

            cm = get_config_manager()
            proactive_cfg = cm.global_config.get("proactive", {}) if cm.global_config else {}
            poll_interval_sec = int(
                proactive_cfg.get("reminder_poll_interval_sec", poll_interval_sec)
            )
        except Exception:
            pass  # best-effort: config unavailable; use default reminder poll interval

        while self._running:
            try:
                from navig.store.runtime import get_runtime_store

                store = get_runtime_store()
                for reminder in store.get_due_reminders():
                    # Per-item guard: one raising reminder must not abort the whole batch —
                    # get_due_reminders() is ORDER BY remind_at, so an unguarded raise here
                    # would skip every later-due reminder this tick (head-of-line block).
                    try:
                        await self._deliver_one_reminder(store, reminder)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "reminder delivery raised (id=%s) — skipping it, continuing batch",
                            reminder.get("id"),
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Reminder poller error: %s", e)

            # Check-ins: re-send snoozed pill cards, close expired prompts as
            # "missed" (never "taken"). Throttled inside; cheap when idle.
            try:
                from navig.checkins import engine as _checkins

                await _checkins.tick(self)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                logger.warning("check-in tick failed", exc_info=True)

            # Once a day, after telegram.daily_clean.hour: take back yesterday's
            # routine messages. A no-op unless enabled; cheap on every other tick.
            try:
                from navig.telegram import chat_tidy

                await chat_tidy.maybe_sweep(self._api_call)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                logger.warning("daily chat tidy failed", exc_info=True)

            await asyncio.sleep(poll_interval_sec)

    async def _deliver_one_reminder(self, store: "Any", reminder: dict) -> None:
        """Deliver ONE due reminder and settle it (complete / retry / fail).

        Extracted from the poll loop so each reminder is isolated and the delivery decision is
        unit-testable. Delivery success is verified before the reminder is completed on BOTH
        paths: the Telegram send (``send_message`` returns falsy on failure) AND the
        secondary-channel fan-out (the notify router returns a per-channel result and never
        raises, so a discarded result silently lost a failed non-Telegram reminder).
        """
        from datetime import datetime
        from datetime import timezone as _tz

        reminder_id = int(reminder.get("id") or 0)
        chat_id = reminder.get("chat_id")
        msg = str(reminder.get("message") or "").strip()
        retry_count = int(reminder.get("retry_count") or 0)
        remind_at_str = str(reminder.get("remind_at") or "")

        # A todo's reminder belongs to an extension the operator can switch off, and
        # switching it off has to stop the pings — the same rule habits follow, where
        # the cron job declines to write the row at all. New rows are already refused
        # (`pim.reminders.reschedule`); this holds back the ones scheduled before the
        # switch was flipped. Held, not failed: the row stays due, so turning the
        # extension back on today still delivers it.
        if reminder_id:
            try:
                from navig.pim.reminders import delivery_suppressed

                if delivery_suppressed(reminder_id):
                    logger.debug(
                        "Reminder id=%s held: the Todo extension is off", reminder_id
                    )
                    return
            except Exception:  # noqa: BLE001 — never let the gate stop a delivery
                logger.debug("reminder id=%s: todo gate unreadable", reminder_id, exc_info=True)

        # The Reminders extension's own promise: while it is off, due chat reminders are
        # held (not failed). Only rows bound for a chat — a chatless deck reminder is not
        # this Telegram extension's to silence.
        if chat_id:
            try:
                from navig.pim.reminders import reminders_extension_holds

                if reminders_extension_holds(reminder_id):
                    logger.debug(
                        "Reminder id=%s held: the Reminders extension is off", reminder_id
                    )
                    return
            except Exception:  # noqa: BLE001 — never let the gate stop a delivery
                logger.debug("reminder id=%s: reminders gate unreadable", reminder_id, exc_info=True)

        # Take the row before sending it. Both gateway processes poll this table, and
        # without a claim each reads a due row before either completes it — the ping
        # went out twice. Tolerable in the operator's DM; not in a client's Business
        # chat. A store without claims (an older test double) keeps the old behaviour.
        if reminder_id and hasattr(store, "claim_reminder"):
            try:
                if not store.claim_reminder(reminder_id):
                    return  # the sibling process has it
            except Exception:  # noqa: BLE001 — a failed claim must not stop delivery
                logger.debug("reminder id=%s: claim failed", reminder_id, exc_info=True)

        if not msg:
            # Genuinely malformed (no message) — close it. A reminder with NO Telegram chat
            # (chat_id 0/None — e.g. a deck-app reminder created with chat_id=0) is NOT
            # malformed: it still delivers via the notify channels (deck feed / email / …).
            # Treating chat_id=0 as malformed here silently dropped every such reminder.
            if reminder_id:
                store.complete_reminder(reminder_id)
            return

        # Staleness check: silently discard reminders older than 24 h
        # (bot was offline; delivering ancient alerts would be confusing)
        _overdue_hours = 0.0
        try:
            _due_dt = datetime.fromisoformat(remind_at_str.rstrip("Z")).replace(tzinfo=_tz.utc)
            _overdue_hours = (datetime.now(_tz.utc) - _due_dt).total_seconds() / 3600
        except Exception:
            pass

        if _overdue_hours > 24:
            if reminder_id:
                store.fail_reminder(reminder_id)
            logger.info(
                "Reminder id=%s silently expired (%.1f h overdue)", reminder_id, _overdue_hours
            )
            return

        # One reminder row is one message in the chat. The claim above stops the second
        # poller, but not a RETRY: when a send reached Telegram and the settle step then
        # failed, the row was pushed 60 s forward and the same words arrived again (the
        # owner reported one reminder twice on 2026-10-26, one copy with raw markdown).
        # Keyed on the chat, the row and the message; a failed send gives the claim back.
        _already_shown: str | None = None
        try:
            from navig.notify import dedupe as _dedupe

            # The row id too: two reminders may carry the same words on purpose.
            _already_shown = _dedupe.payload_key("reminder", str(chat_id), str(reminder_id), msg)
            if not _dedupe.claim(_already_shown, 900):
                logger.info(
                    "reminder id=%s already delivered in this window; closing it", reminder_id
                )
                if reminder_id:
                    store.complete_reminder(reminder_id)
                return
        except Exception:  # noqa: BLE001 — a dedupe read must never cost the delivery
            logger.debug("reminder dedupe claim failed", exc_info=True)
            _already_shown = None

        # Add a "missed" notice when first delivering an overdue reminder
        # The header follows the global language — it used to be an English
        # literal above a reminder body that had been translated.
        from navig.core import i18n as _i18n

        _header = _i18n.t("notify.reminder.header")
        if _overdue_hours > 1 and retry_count == 0:
            # Show the due time in server-local timezone so it matches the time the user
            # originally entered (e.g. "23:30" not UTC)
            try:
                _due_local = (
                    datetime.fromisoformat(remind_at_str.rstrip("Z"))
                    .replace(tzinfo=_tz.utc)
                    .astimezone()
                )
                _due_label = _due_local.strftime("%Y-%m-%d %H:%M")
            except Exception:
                _due_label = remind_at_str.replace("T", " ")[:16]
            _header = _i18n.t("notify.reminder.missed", due=_due_label)

        # A shared Business-chat list's item pings THAT chat (see pim.service._delivery).
        if reminder.get("bcid") and chat_id:
            await self._deliver_business_reminder(store, reminder, _header)
            return

        # Resolve the reminder's channels once (the matrix decides whether Telegram fires and
        # which other channels — deck feed / email / sms / … — also receive it). Telegram can
        # only be a delivery channel when there is actually a chat to send to: a chat-less
        # reminder delivers purely via the other channels.
        _has_tg_target = bool(chat_id)
        _tg_on = _has_tg_target
        _others: list[str] = []
        try:
            from navig.notify import prefs as _notify_prefs

            _tg_on = _has_tg_target and _notify_prefs.is_enabled("reminder", "telegram")
            _others = [c for c in _notify_prefs.enabled_channels("reminder") if c != "telegram"]
        except Exception:
            logger.debug("notify reminder prefs read failed", exc_info=True)

        # Fan out to the secondary (non-Telegram) channels. When Telegram is the PRIMARY
        # delivery, only on the first attempt (retry_count == 0) so Telegram retries don't
        # re-spam the deck/email copies; when Telegram is OFF those channels ARE the delivery,
        # so (re)attempt them on every try. `_others_delivered` stays None when nothing was
        # actually attempted (no channels / muted / master-off / quiet hours) — the user's
        # config, not a delivery failure.
        _others_delivered: bool | None = None
        if _others and (not _tg_on or retry_count == 0):
            try:
                from navig.notify import dispatch as _notify_dispatch

                _result = await _notify_dispatch(
                    "reminder",
                    _tr("tg.mainx.reminder_title"),
                    msg,
                    data={"reminder_id": reminder_id},
                    only_channels=_others,
                )
                _chans = _result.get("channels", []) if isinstance(_result, dict) else []
                if _chans:  # empty => nothing dispatched (muted / master-off / quiet hours)
                    _others_delivered = any(c.get("ok") for c in _chans)
            except Exception:
                logger.debug("notify reminder fan-out failed", exc_info=True)
                _others_delivered = False

        if not _tg_on:
            # Telegram is not a reminder channel, so delivery success is whether a secondary
            # channel actually delivered — NOT an unconditional complete (which silently lost a
            # reminder whose only channel failed, with no retry). None => nothing was attempted
            # (muted / master-off) → complete so it doesn't churn retries against no channels.
            if _others_delivered is None:
                if reminder_id:
                    store.complete_reminder(reminder_id)
                return
            _settle_reminder(store, reminder_id, bool(_others_delivered), retry_count, chat_id, msg)
            return

        from navig.telegram import chat_tidy

        # A card (bold title · italic "when" · details), not the escaped raw string:
        # a pasted appointment used to arrive as one unbroken blob.
        try:
            from navig.telegram.reminder_card import render as _render_reminder

            _card = _render_reminder(_header, msg)
        except Exception:  # noqa: BLE001 — formatting must never cost the delivery
            logger.debug("reminder card render failed; sending escaped text", exc_info=True)
            _card = f"{_header}\n{html.escape(msg)}"

        # The rich twin: a real headline, a live countdown and (for a pasted
        # appointment) a key/value sheet instead of a run-on paragraph.
        _due_unix: int | None = None
        try:
            _due_unix = int(
                datetime.fromisoformat(remind_at_str.rstrip("Z"))
                .replace(tzinfo=_tz.utc).timestamp()
            )
        except Exception:  # noqa: BLE001 — an unreadable time only loses the countdown
            _due_unix = None

        _rich_card: str | None = None
        try:
            from navig.telegram.reminder_card import render_rich as _render_reminder_rich

            _rich_card = _render_reminder_rich(_header, msg, due_unix=_due_unix)
        except Exception:  # noqa: BLE001
            logger.debug("reminder rich render failed; classic only", exc_info=True)
            _rich_card = None

        # Done / +1 h, so a ping that lands at a bad moment is one tap from gone or
        # from another hour — the row is already known here, so no lookup is needed.
        _rem_kb: list[list[dict]] | None = None
        if reminder_id:
            try:
                from navig.telegram.reminder_card import keyboard as _reminder_keyboard

                _rem_kb = _reminder_keyboard(reminder_id)
            except Exception:  # noqa: BLE001 — buttons are an extra, not the delivery
                logger.debug("reminder keyboard build failed", exc_info=True)

        # The operator's own reminders (their DM — a positive chat id) follow the
        # `reminder` type's Telegram chat/sound setting (Notifications → Telegram
        # chats). A reminder that belongs to a group stays in that group.
        _routed = False
        if int(chat_id) > 0:
            try:
                from navig.notify import telegram_routes

                _routed = telegram_routes.wants_direct_delivery("reminder")
            except Exception:  # noqa: BLE001 — a routing read must never cost the delivery
                logger.debug("reminder route read failed", exc_info=True)

        # A "3 days / 1 day before" warning stays: the deadline is still ahead, and
        # tomorrow's tidy would delete the only note of it.
        from contextlib import nullcontext as _nullcontext

        from navig.pim.reminders import is_advance_warning

        _tidy = (_nullcontext() if is_advance_warning(reminder_id)
                 else chat_tidy.routine("reminder"))
        with _tidy:
            if _routed:
                from navig.notify import telegram_routes

                sent, _detail = await asyncio.to_thread(
                    telegram_routes.deliver,
                    "reminder",
                    _card,
                    fallback_chat_id=str(chat_id),
                    **({"keyboard": _rem_kb} if _rem_kb else {}),
                )
            else:
                rich_send = getattr(self, "send_rich_message", None) if _rich_card else None
                if rich_send is not None:
                    sent = await rich_send(
                        int(chat_id), html=_rich_card, fallback_html=_card,
                        keyboard=_rem_kb,
                    )
                else:
                    sent = None
                if not sent:
                    # The rich body is a costume, not the message: when it returns None
                    # (no bot session yet, rich messages refused, or a channel without the
                    # method) the classic HTML body is the floor, so a reminder is never
                    # counted as undeliverable while nothing reached the chat.
                    sent = await self.send_message(
                        int(chat_id),
                        _card,
                        parse_mode="HTML",
                        keyboard=_rem_kb,
                    )
        if not sent and _already_shown:
            # Nothing reached the chat, so the next retry must be allowed to try again.
            try:
                from navig.notify import dedupe as _dedupe

                _dedupe.release(_already_shown)
            except Exception:  # noqa: BLE001
                logger.debug("reminder dedupe release failed", exc_info=True)
        _settle_reminder(store, reminder_id, bool(sent), retry_count, chat_id, msg)

    async def _deliver_business_reminder(self, store: "Any", reminder: dict, header: str) -> None:
        """Post a shared-list ping into its Business chat; never retry into a refusal.

        Telegram refuses a business post when the chat has had no recent activity or the
        connection lost its reply right. Retrying a refusal only repeats it, so the
        owner gets the ping in their DM — with a line saying where it was meant to go —
        and the row is completed either way. With the `business` extension or the
        shared list (`telegram.business.shared_todo`) off, the DM is the only target.
        """
        reminder_id = int(reminder.get("id") or 0)
        chat_id = int(reminder.get("chat_id") or 0)
        owner_id = int(reminder.get("user_id") or 0)
        msg = str(reminder.get("message") or "").strip()
        try:
            from navig.telegram.reminder_card import render as _render_reminder

            card = _render_reminder(header, msg)
        except Exception:  # noqa: BLE001
            card = f"{header}\n{html.escape(msg)}"

        business_on = True
        try:
            from navig.gateway.channels.telegram_extensions import is_enabled

            business_on = is_enabled("business")
        except Exception:  # noqa: BLE001
            logger.debug("business extension state unreadable", exc_info=True)
        if business_on:
            # The shared-list switch gates delivery too, not just the command: a ping
            # scheduled before it was turned off must not still post into the chat.
            from navig.telegram import biz_todo

            business_on = biz_todo._enabled()

        sent = None
        if business_on:
            try:
                sent = await self._api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": card,
                        "parse_mode": "HTML",
                        "business_connection_id": str(reminder["bcid"]),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.info("business reminder id=%s refused by Telegram; sending to the DM", reminder_id)
                sent = None
        if not sent and owner_id:
            from navig.core import i18n as _i18n

            note = _i18n.t("notify.reminder.biz_fallback")
            if note == "notify.reminder.biz_fallback":
                note = "(Telegram would not post this in the chat, so it is here.)"
            from navig.telegram import chat_tidy  # noqa: PLC0415

            try:
                with chat_tidy.routine("reminder"):
                    await self.send_message(
                        owner_id, f"{card}\n<i>{html.escape(note)}</i>", parse_mode="HTML")
            except Exception:  # noqa: BLE001
                logger.warning("business reminder id=%s: DM fallback failed too", reminder_id)
        if reminder_id:
            store.complete_reminder(reminder_id)

    # ── Webhook mode ───────────────────────────────────────────────

    def _heal_stale_tenant(self) -> bool:
        """Repair a webhook URL left pointing at a dead lighthouse tenant.

        ``telegram.webhook_url`` embeds ``sha256(deck.api_key)`` — the Durable Object
        the edge routes updates to. Rotating ``deck.api_key`` silently orphans it: the
        edge keeps receiving Telegram's POSTs on the OLD tenant, whose DO has no uplink
        socket, so it queues them and acks 202 — while the brain, attached to the NEW
        tenant, reports "uplink online". Inbound dies completely with every light green.

        Re-registering the stale URL every boot is what makes it permanent, so we
        correct it here, before setWebhook, and persist it for the next boot.

        Returns True when a rotation was detected and healed — the caller then also
        re-points the OTHER derivatives the same rotation orphaned (the Mini App
        button). The gateway rotates ``deck.api_key`` itself (mints one when missing,
        force-upgrades a weak one), so this path is the only thing standing between a
        self-inflicted rotation and a dead bot.
        """
        try:
            from navig.telegram.updates import corrected_webhook_url

            fixed = corrected_webhook_url(self.webhook_url)
            if not fixed:
                return False
            logger.warning(
                "Telegram webhook pointed at a stale lighthouse tenant (deck.api_key "
                "was rotated) — every inbound update was being queued at the edge and "
                "never delivered. Self-healing to the live tenant."
            )
            self.webhook_url = fixed
            from navig.core import Config

            cfg = Config()
            cfg.set("telegram.webhook_url", fixed, scope="global")
            cfg.save(scope="global")
            # Recorded ONLY after the repair is persisted, so this reports a heal that
            # actually happened. A rescue nobody can see is how this failure hid in the
            # first place: the bot went 100% deaf while every light stayed green. The
            # incident surfaces in `navig doctor` -> Config Health and, in the daemon,
            # pushes out the notify path — the operator learns their key rotated.
            # Recorded ONLY after the repair is persisted, so this reports a heal that
            # actually happened. A rescue nobody can see is how this failure hid in the
            # first place: the bot went 100% deaf while every light stayed green. The
            # incident surfaces in `navig doctor` -> Config Health and, in the daemon,
            # pushes out the notify path — the operator learns their key rotated.
            from navig.core import incidents

            incidents.record(incidents.WEBHOOK_TENANT_HEALED)
            return True
        except Exception:  # noqa: BLE001 — never block startup on the self-heal
            logger.debug("webhook tenant self-heal skipped", exc_info=True)
            return False

    async def _heal_menu_button(self) -> None:
        """The SAME rotation that orphaned the webhook also orphaned the Mini App button.

        The button's URL embeds the RAW ``deck.api_key`` (``/connect?key=…``), which the
        deck seeds into localStorage to reach the brain. After a rotation it seeds a dead
        key, so the Mini App opens to a blank screen / 401. Only run on the heal path —
        we don't touch a healthy button on every boot.
        """
        try:
            from navig.cloud.rotation import menu_button_url

            url = menu_button_url()
            if not url:
                return  # no deck deployed — no button to fix
            await self._api_call(
                "setChatMenuButton",
                {
                    "menu_button": {
                        "type": "web_app",
                        "text": "NAVIG Deck",
                        "web_app": {"url": url},
                    }
                },
            )
            logger.info("Mini App menu button re-pointed at the live key.")
            # A per-chat override still shadows the default we just fixed for that
            # chat — sweep them too (blocking Telegram calls → off the event loop).
            import asyncio

            from navig.cloud.rotation import clear_stale_chat_menu_buttons

            await asyncio.to_thread(clear_stale_chat_menu_buttons, None, token=self.bot_token)
        except Exception:  # noqa: BLE001 — never block startup on this
            logger.debug("menu button self-heal skipped", exc_info=True)

    def _drop_pending_on_webhook(self) -> bool:
        """May ``setWebhook`` discard Telegram's queued backlog? **No**, by default.

        Dropping is destructive, and it used to happen on EVERY boot
        (``drop_pending_updates: True`` was a constant). A restart, or a second machine
        booting later, therefore threw away real messages with no trace. The only place
        that may discard is an explicit mode transition (``navig brain telegram webhook
        --drop-pending``), which records what it did.

        Config key: ``telegram.webhook.drop_pending`` (read through ``coerce_bool``
        because `navig config set` stores the raw string "false").
        """
        raw: object = None
        try:
            manager = getattr(getattr(self, "gateway", None), "config_manager", None)
            cfg = getattr(manager, "global_config", None) or {}
            section = cfg.get("telegram") if isinstance(cfg, dict) else None
            webhook = section.get("webhook") if isinstance(section, dict) else None
            raw = webhook.get("drop_pending") if isinstance(webhook, dict) else None
        except Exception:  # noqa: BLE001 — an unreadable config must not change behaviour
            raw = None
        from navig.core.coerce import coerce_bool

        return coerce_bool(raw, default=False)

    async def _setup_webhook(self):
        """Register the webhook URL with Telegram and delete any pending updates.

        setWebhook failures are often *transient* — most commonly Telegram itself
        briefly failing to resolve the edge host ("bad webhook: Failed to resolve
        host: Temporary failure in name resolution"), which clears within seconds.
        We retry a few times with backoff before giving up, so a momentary DNS blip
        on Telegram's side doesn't demote the brain to polling for the whole session
        (which, in lighthouse mode, also bypasses the edge uplink). If the edge is
        genuinely unreachable, we still fall back to polling so the bot keeps working.
        """
        if self._heal_stale_tenant():
            # A rotation was detected. It orphaned the Mini App button too.
            await self._heal_menu_button()

        # Defense in depth: the channel start already checked the mode, but this is the
        # method that TAKES the bot away from whoever is polling, so the guard lives
        # here too — a future caller that reaches setWebhook directly must still be the
        # Brain's delivery owner.
        from navig.brain import telegram_mode as _brain_tg

        _brain_tg.authorize_delivery_mode(_brain_tg.MODE_WEBHOOK)

        from navig.telegram.updates import ALLOWED_UPDATES

        params: dict[str, Any] = {
            "url": self.webhook_url,
            "allowed_updates": ALLOWED_UPDATES,
            # NOT True. This used to drop the backlog on EVERY boot, so a restart — or a
            # second machine booting later — silently discarded real messages. The
            # transition command (`navig brain telegram webhook --drop-pending`) is the
            # only place that discards, and only when asked.
            "drop_pending_updates": self._drop_pending_on_webhook(),
        }
        if not self.webhook_secret:
            # A webhook with no secret is an open door: handle_webhook_update refuses
            # every pushed update that cannot prove where it came from. Give this one a
            # secret before registering it, so Telegram sends it back with each update.
            self.webhook_secret = self._mint_webhook_secret()
        params["secret_token"] = self.webhook_secret

        # Seconds to wait between attempts; total attempts = len + 1 (~10s worst case).
        backoffs = (3, 7)
        for attempt in range(len(backoffs) + 1):
            if not self._running:
                return  # channel stopped mid-setup — abandon quietly
            result = await self._api_call("setWebhook", params)
            if result is not None:
                logger.info("Telegram webhook set: %s", self.webhook_url)
                return
            if attempt < len(backoffs):
                delay = backoffs[attempt]
                logger.warning(
                    "setWebhook failed (attempt %d/%d) — retrying in %ds "
                    "(usually a transient DNS failure on Telegram's side)",
                    attempt + 1, len(backoffs) + 1, delay,
                )
                await asyncio.sleep(delay)

        logger.error(
            "Failed to set Telegram webhook after %d attempts — falling back to polling",
            len(backoffs) + 1,
        )
        self._use_webhook = False
        # Guard against duplicate poll tasks
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_updates())
        else:
            logger.warning("Poll task already running — skipping duplicate")

    def _mint_webhook_secret(self) -> str:
        """A new webhook secret, saved for the next boot when the config can take it.

        Saving is best-effort: this method is only called on the way into setWebhook,
        which registers whatever secret this boot holds, so a secret that could not be
        saved is simply minted again next time.
        """
        import secrets as _secrets

        secret = _secrets.token_hex(24)
        try:
            from navig.core import Config, incidents

            cfg = Config()
            cfg.set("telegram.webhook_secret", secret, scope="global")
            cfg.save(scope="global")
            incidents.record(incidents.WEBHOOK_SECRET_MINTED)
        except Exception:  # noqa: BLE001 — never block startup on persistence
            logger.warning(
                "Telegram webhook secret generated but not saved; a new one will be "
                "registered on the next start",
                exc_info=True,
            )
        return secret

    async def handle_webhook_update(self, update: dict, secret_header: str = "") -> bool:
        """
        Process a webhook update pushed by Telegram.

        Called by the gateway HTTP server when it receives a POST to the
        webhook route.  Returns True if the update was accepted.

        Args:
            update: Raw Telegram Update JSON dict.
            secret_header: Value of the ``X-Telegram-Bot-Api-Secret-Token``
                           header sent by Telegram (for HMAC validation).
        """
        # The secret is the ONLY thing that says an update came from Telegram: the route
        # is reachable by anything that can reach the port, and the sender id inside an
        # update is whatever the sender wrote. So no configured secret means no pushed
        # update is accepted. This check used to be skipped when no secret was set, which
        # is every bot that long-polls: anyone on the network could POST an update
        # carrying the operator's Telegram id and have it run as the operator.
        # (A webhook registered by NAVIG always has a secret: _setup_webhook mints one.)
        if not self.webhook_secret:
            logger.warning(
                "Pushed Telegram update refused: no telegram.webhook_secret is configured, "
                "so its origin cannot be verified"
            )
            return False
        # Constant-time compare to avoid a timing side-channel on the webhook secret (R9;
        # mirrors the deck api_key hardening in gateway/deck/auth.py). Compared as bytes:
        # compare_digest raises on non-ASCII text, and a header is attacker-chosen.
        if not hmac.compare_digest(
            (secret_header or "").encode("utf-8", "surrogatepass"),
            self.webhook_secret.encode("utf-8", "surrogatepass"),
        ):
            logger.warning("Webhook secret mismatch — rejecting update")
            return False

        if not self._running:
            return False

        # Stamp the health clock on every accepted webhook update — the poll loop
        # does the same per cycle (see _poll_updates). Keeps _last_event_at honest
        # in webhook mode for status/observability (the health monitor itself no
        # longer flags webhook channels on silence).
        self._last_event_at = time.monotonic()

        # Update-id idempotency. RECORDED BEFORE DISPATCH: the lighthouse edge
        # 504s after 30s while this pipeline can run 60s+, so Telegram's retry
        # arrives WHILE the first delivery is still processing — record-after
        # would let it through and reproduce the triple-vision loop. At-most-once
        # by design: if processing crashes this update is dropped (Telegram's own
        # ACK is independent of outcome, so retries are not a recovery mechanism
        # here — a forget-on-exception would re-run vision+agent on every retry
        # of a failing update). After the secret check so an unauthenticated POST
        # cannot poison the durable ledger.
        # update_ids are bot-scoped: the key carries the bot id (the token's part before
        # ":") so a replacement bot sharing dedup_updates.json never collides with the
        # old bot's retained ids and gets its updates acked unprocessed.
        update_id = update.get("update_id")
        _bot_id = str(self.bot_token or "").split(":", 1)[0]
        if update_id is not None and self._update_dedupe.check_and_record(
            f"{_bot_id}:{update_id}"
        ):
            logger.info(
                "Duplicate telegram update_id=%s — already accepted, skipping replay",
                update_id,
            )
            return True  # ACK accepted → callers return 200 → Telegram stops retrying

        try:
            await self._run_update_with_turn(update)
            return True
        except Exception as e:
            logger.error("Webhook update processing error: %s", e)
            return False

    @staticmethod
    def _note_feed_touched(chat_id: Any, message_id: Any) -> None:
        """Off the handler's path: a button must never wait for bookkeeping."""
        from navig.core.background import spawn
        from navig.notify.telegram_sync import note_touched

        spawn(note_touched(chat_id, message_id), name="feed-touched")

    async def _reject_disabled_extension_callback(
        self,
        callback_query: dict,
        cb_data: str,
        chat_id: int,
        message_id: int | None,
    ) -> bool:
        """Return True to let a button press through, False once it is handled.

        A button belonging to a switched-off extension gets an explaining alert
        and the card cleans itself up on that first tap: the dead buttons are
        stripped (``_api_call`` runs the same filter, so re-sending the message's
        own markup is enough to prune it) while the message TEXT is left alone —
        the operator may switch the extension back on in a minute, and destroying
        their history is not reversible.

        Fails OPEN: any error lets the press through to the normal router.
        """
        try:
            from navig.gateway.channels.telegram_extensions import (
                callback_enabled,
                stale_button_answer,
            )

            if callback_enabled(cb_data):
                return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("callback extension gate skipped: %s", exc)
            return True

        # The rejecting gate itself used to be log-silent: the operator got a
        # toast and the log got nothing, so "extension off" and "never arrived"
        # looked identical the next day.
        logger.info("callback rejected (extension off): %s", (cb_data or "?")[:60])

        try:
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": callback_query.get("id", ""),
                    "text": stale_button_answer(cb_data),
                    "show_alert": True,
                },
            )
        except Exception:  # noqa: BLE001
            pass

        markup = (callback_query.get("message") or {}).get("reply_markup")
        if markup and message_id is not None:
            try:
                await self._api_call(
                    "editMessageReplyMarkup",
                    {
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "reply_markup": markup,
                    },
                )
            except Exception:  # noqa: BLE001
                # Too old, not ours, or unchanged — the alert already explained it.
                pass
        return False

    @staticmethod
    def _update_chat_id(update: dict) -> int | None:
        """The chat an inbound *message* belongs to (callbacks/edits are not turns)."""
        message = update.get("message") if isinstance(update, dict) else None
        if not isinstance(message, dict):
            return None
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        chat_id = chat.get("id")
        try:
            return int(chat_id) if chat_id is not None else None
        except (TypeError, ValueError):
            return None

    async def _run_update_with_turn(self, update: dict) -> None:
        """Process one update, marking the chat busy so digest cards wait for the reply.

        The 2026-10-22 review card landed while the operator's 08:29 question was still
        being answered (reply 08:32): a scheduled message visually replaced the answer.
        """
        chat_id = self._update_chat_id(update)
        if chat_id is None:
            await self._process_update(update)
            return
        from navig.telegram import receipts, turn_state

        receipt = receipts.record_received(update)
        turn_state.mark_started(chat_id)
        status, detail = "responded", ""
        try:
            await self._process_update(update)
        except BaseException as exc:  # noqa: BLE001 — record, then let the caller decide
            status, detail = "failed", f"{type(exc).__name__}: {exc}"
            raise
        finally:
            receipts.record_terminal(receipt, status, detail)
            turn_state.mark_finished(chat_id)
            await self._drain_deferred_cards(chat_id)

    async def _drain_deferred_cards(self, chat_id: int) -> None:
        """Deliver digest cards parked while this chat's turn was in flight."""
        try:
            from navig.telegram import turn_state

            pending = turn_state.take_deferred(chat_id)
            if not pending:
                return
            from navig.telegram import cards

            for item in pending:
                screen, context = turn_state.build_card(item)
                await cards.send_card(chat_id, screen, context, channel=self, force=True)
        except Exception:  # noqa: BLE001 — never let a drain break the turn's ack
            logger.debug("deferred card drain failed", exc_info=True)

    async def _process_update(self, update: dict):
        """Process a single update from Telegram."""
        _FORUM_THREAD.set(None)   # a clean slate per update; see the contextvar's comment
        # ── Network-manager catalog ingestion ── best-effort, never blocks dispatch.
        #    Also captures channel_post updates the assistant flow ignores below.
        try:
            from navig.gateway.channels.telegram_catalog_ingest import ingest_update
            from navig.gateway.channels.telegram_extensions import is_enabled

            # AND with the feature's own telegram.catalog.enabled check, which
            # ingest_update still applies — an extension that is off today stays
            # off for two independent reasons.
            if is_enabled("media"):
                await ingest_update(self, update)
        except Exception as _cat_exc:  # noqa: BLE001
            logger.debug("Telegram catalog ingest skipped: %s", _cat_exc)

        # ── Telegram Business updates (the owner's business-profile conversations) ──
        #    DATA ONLY: cataloged, and on delete the owner is DM'd. Business messages
        #    are NEVER routed to the command/slash dispatch (a counterparty must never
        #    reach the system). See navig.telegram.business + the security model.
        _biz_keys = (
            "business_connection", "business_message",
            "edited_business_message", "deleted_business_messages",
        )
        try:
            from navig.gateway.channels.telegram_extensions import is_enabled

            # Business inbox switched off: DROP the update rather than fall
            # through. Falling through is not an option here — the dispatch below
            # must never see a counterparty's message, which is the whole point of
            # the separate business path. This is also exactly what
            # telegram.business.enabled=false has always meant.
            if any(k in update for k in _biz_keys) and not is_enabled("business"):
                return

            from navig.telegram import business as _tg_business

            if _bc := update.get("business_connection"):
                await _tg_business.handle_business_connection(self, _bc)
                return
            if _bm := update.get("business_message"):
                await _tg_business.handle_business_message(self, _bm)
                return
            if _ebm := update.get("edited_business_message"):
                await _tg_business.handle_business_message(self, _ebm, edited=True)
                return
            if _dbm := update.get("deleted_business_messages"):
                await _tg_business.handle_deleted_business_messages(self, _dbm)
                return
        except Exception as _biz_exc:  # noqa: BLE001
            logger.warning("Telegram business update handling failed: %s", _biz_exc)

        # ── A post in the reminder channel becomes a task + reminder ──
        #    (navig.telegram.channel_capture). Only the chat the `reminder` type is
        #    routed to; every other channel post flows on unchanged.
        if _cp := update.get("channel_post"):
            try:
                from navig.telegram import channel_capture

                if await channel_capture.handle_channel_post(self, _cp):
                    return
            except Exception as _cap_exc:  # noqa: BLE001
                logger.warning("Reminder channel capture failed: %s", _cap_exc)

        # Message reactions are no longer an action trigger — replaced by reply
        # keywords (see navig.telegram.reply_actions). Ignore them quietly.
        if update.get("message_reaction"):
            return

        # ── Handle inline queries (@botname query) ──────────────────────────
        if iq := update.get("inline_query"):
            from navig.gateway.channels.telegram_extensions import is_enabled

            if HAS_INLINE and is_enabled("inline"):
                try:
                    import functools

                    fn = functools.partial(
                        _TelegramInlineMixin._on_inline_query, self
                    )
                    await fn(iq)
                except Exception as _iq_exc:  # noqa: BLE001
                    logger.warning("Inline query dispatch failed: %s", _iq_exc)
            return

        # ── Handle callback queries (inline button presses) ──
        callback_query = update.get("callback_query")
        if callback_query:
            cb_user = callback_query.get("from", {})
            cb_user_id = cb_user.get("id")
            cb_message = callback_query.get("message") or {}
            cb_chat = cb_message.get("chat", {})
            cb_message_id = cb_message.get("message_id")
            cb_is_group = cb_chat.get("type") in ("group", "supergroup")
            cb_chat_id_cq = cb_chat.get("id", 0)
            if not self._is_user_authorized(cb_user_id, cb_chat_id_cq, cb_is_group):
                logger.warning("Unauthorized callback: user_id=%s", cb_user_id)
                return
            cb_data = callback_query.get("data", "")
            # Arrival leaves a trace: without it, a press that dies in a
            # DEBUG-logging catch below — or on a gate that only toasts — is
            # indistinguishable from "the press never happened". That is
            # exactly how the owner's live ⬇️ tap vanished with zero log
            # lines (2026-10-20, gateway.log).
            logger.info(
                "callback: %s chat=%s message=%s",
                (cb_data or "?")[:60],
                cb_chat_id_cq,
                "present" if cb_message.get("message_id") else "MISSING",
            )
            # A pressed notification has been read: its Feed row follows.
            self._note_feed_touched(cb_chat_id_cq, cb_message_id)

            # ── Extension gate ─────────────────────────────────────────────
            # Placed ABOVE every branch below, deliberately: `slash:` (next)
            # re-dispatches any registry command by name and checks nothing, so
            # a button on a weeks-old card was a live bypass of the whole gate.
            # One insert here covers slash:, host_use: and the entire
            # CallbackHandler chain — ~34 prefixes.
            #
            # A stale button answers politely and cleans itself up rather than
            # failing silently; nothing is deleted, because the operator may
            # switch the extension back on a minute later.
            if not await self._reject_disabled_extension_callback(
                callback_query, cb_data, cb_chat_id_cq, cb_message_id
            ):
                return

            # ── Inert buttons (pagers, state chips, disabled actions) ──────
            # A card needs buttons that carry STATE — "2 / 5", a greyed action —
            # and every one of them must still answer the press: an unanswered
            # callback spins for 30 s in the client and reads as a broken card.
            # An answer with no text is an invisible no-op.
            if cb_data.startswith("noop"):
                try:
                    await self._api_call(
                        "answerCallbackQuery",
                        {"callback_query_id": callback_query["id"]},
                    )
                except Exception:
                    pass
                return

            # ── Plugin-owned buttons (navig/telegram/plugin_callbacks.py) ──
            # After authorisation and the extension gate; the registry applies the
            # plugin's own module switch. Core prefixes cannot be claimed by a plugin.
            from navig.telegram import plugin_callbacks

            if await plugin_callbacks.dispatch(self, callback_query, cb_data):
                return

            # ── Card framework (navig/telegram/cards.py) ──────────────────
            # One message that edits itself: Open/View expands, Back returns, Close
            # collapses. The framework answers the press itself (no spinner left
            # running) and applies the owning plugin's module switch, so the branch
            # here is only the routing decision.
            if cb_data.startswith("cd:"):
                from navig.telegram import cards as card_actions

                await card_actions.dispatch(self, callback_query, cb_data)
                return

            # ── pr: prompt library card + picker (navig/telegram/prompt_actions.py) ──
            if cb_data.startswith("pr:"):
                from navig.telegram import prompt_actions

                await prompt_actions.handle_callback(self, callback_query, cb_data)
                return

            # ── ib: inbox triage cards (navig/telegram/telegram_triage.py) ────
            # Owned by the `inbox` Telegram extension, so the extension gate above
            # has already refused a press from a switched-off install.
            if cb_data.startswith("ib:"):
                from navig.telegram import telegram_triage

                await telegram_triage.handle_callback(self, callback_query, cb_data)
                return

            # ── slash: monitoring refresh/nav buttons ──────────────────────
            if cb_data.startswith("slash:"):
                cmd_name = cb_data[6:]  # e.g. "disk", "memory"
                try:
                    await self._api_call(
                        "answerCallbackQuery",
                        {"callback_query_id": callback_query["id"]},
                    )
                except Exception:
                    pass
                handler_fn = None
                try:
                    import functools

                    from navig.gateway.channels.telegram_commands import (
                        _SLASH_REGISTRY as _sr,
                    )
                    from navig.gateway.channels.telegram_commands import (
                        TelegramCommandsMixin,
                    )

                    _entry = next(
                        (e for e in _sr if e.command == cmd_name and e.handler), None
                    )
                    if _entry:
                        # Try self first (in case the method was mixed in at runtime)
                        handler_fn = getattr(self, _entry.handler, None)
                        # Fall back to the mixin (TelegramChannel doesn't inherit it)
                        if handler_fn is None:
                            mixin_fn = getattr(TelegramCommandsMixin, _entry.handler, None)
                            if mixin_fn is not None:
                                handler_fn = functools.partial(mixin_fn, self)
                except Exception:
                    pass
                if handler_fn:
                    try:
                        import inspect as _insp
                        _sig = _insp.signature(handler_fn)
                        _kw = {
                            "chat_id": cb_chat_id_cq,
                            "user_id": cb_user_id,
                            "message_id": cb_message_id,
                            "metadata": {},
                        }
                        _kw = {k: v for k, v in _kw.items() if k in _sig.parameters}
                        await handler_fn(**_kw)
                    except Exception as exc:
                        logger.error("slash: callback handler %r error: %s", cmd_name, exc)
                return
            # -- host_use: switch active host and refresh card --------------------
            if cb_data.startswith("host_use:"):
                host_name_cb = cb_data[9:]
                try:
                    await self._api_call(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": callback_query["id"],
                            "text": _tr("tg.main.switched_to", name=host_name_cb),
                            "show_alert": False,
                        },
                    )
                except Exception:
                    pass
                try:
                    from navig.config import get_config_manager

                    get_config_manager().set_active_host(host_name_cb)
                except Exception as _use_exc:  # noqa: BLE001
                    logger.warning("host_use: switch failed for %r: %s", host_name_cb, _use_exc)
                # Refresh hosts card in-place
                try:
                    import functools as _ft

                    from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

                    await _ft.partial(TelegramCommandsMixin._handle_hosts_cmd, self)(
                        chat_id=cb_chat_id_cq,
                        user_id=cb_user_id,
                        metadata={},
                        message_id=cb_message_id,
                    )
                except Exception as _ref_exc:  # noqa: BLE001
                    logger.error("host_use: refresh hosts card failed: %s", _ref_exc)
                return

            # The sibling of host_use: above. It was emitted by the /apps card and
            # routed by NOTHING, so every tap answered "Button expired" -- flagged in
            # the extensions catalog as a pre-existing defect, and fixed here.
            if cb_data.startswith("app_use:"):
                app_name_cb = cb_data[len("app_use:"):]
                # Switch FIRST, then toast the outcome: a toast sent before the
                # attempt said "Switched" even when the switch raised. A stale card
                # can also name an app deleted since it rendered, and set_active_app()
                # does not validate -- it would overwrite a good cache with a dead
                # name, so check against the host the card was built for.
                switched = False
                gone = False
                try:
                    from navig.config import get_config_manager

                    _cm = get_config_manager()
                    _host = _cm.get_active_host() or "localhost"
                    if _cm.app_exists(_host, app_name_cb):
                        # set_active_app takes (app_name, local=False) -- no host.
                        _cm.set_active_app(app_name_cb)
                        switched = True
                    else:
                        gone = True
                except Exception as _app_exc:  # noqa: BLE001
                    logger.warning("app_use: switch failed for %r: %s", app_name_cb, _app_exc)
                try:
                    await self._api_call(
                        "answerCallbackQuery",
                        {
                            "callback_query_id": callback_query["id"],
                            "text": (
                                _tr("tg.main.switched_to", name=app_name_cb)
                                if switched
                                else _tr("tg.main.app_gone", name=app_name_cb)
                                if gone
                                else _tr("tg.main.switch_failed", name=app_name_cb)
                            ),
                            "show_alert": not (switched or gone),
                        },
                    )
                except Exception:
                    pass
                # Refresh the apps card in place either way: a stale card is redrawn
                # from the current app list, and a failed refresh must not read as a
                # failed switch -- the toast above already reported that.
                try:
                    import functools as _ft

                    from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

                    await _ft.partial(TelegramCommandsMixin._handle_apps_cmd, self)(
                        chat_id=cb_chat_id_cq,
                        user_id=cb_user_id,
                        metadata={},
                        message_id=cb_message_id,
                    )
                except Exception as _refresh_exc:  # noqa: BLE001
                    logger.error("app_use: refresh apps card failed: %s", _refresh_exc)
                return
            if self._cb_handler:
                try:
                    await self._cb_handler.handle(callback_query)
                except Exception as e:
                    logger.error("Callback handler error: %s", e)
            return

        message = update.get("message", {})
        if not message:
            return

        chat = message.get("chat", {})
        sender = message.get("from", {})
        text = message.get("text", "")

        chat_id = chat.get("id")
        user_id = sender.get("id")
        username = sender.get("username", str(user_id))
        is_group = chat.get("type") in ("group", "supergroup")
        message_id = message.get("message_id")
        reply_to_msg = message.get("reply_to_message", {})
        reply_to_message_id = reply_to_msg.get("message_id")

        _voice_lang = ""  # detected language from STT (empty for text messages)
        # Captured by BOTH photo paths (bare + captioned) and injected into
        # metadata["photo_context"] further down. Declared HERE — before the
        # non-text branch — because the bare-photo path sets it during its
        # fall-through; a declaration at the captioned site would clobber it.
        photo_result: PhotoVisionResult | None = None
        # True when a photo with NO caption is routed into the normal pipeline
        # with a synthetic instruction as `text` (OCR rides photo_context).
        bare_photo = False
        # Decided ONCE, before any media handling: every media intercept below
        # (audio card, voice STT, photo vision, `/read`, `/courrier` filing) downloads
        # sender-supplied data or spends OCR/model budget, so none of it may run for a
        # sender the access gate would refuse.
        is_authorized = self._is_user_authorized(user_id, chat_id, is_group)
        # ── Handle non-text messages (voice, sticker, photo, etc.) ──
        if not text and not message.get("caption"):
            # Check what kind of non-text content it is
            if message.get("voice") or message.get("audio"):
                content_type = "voice"
            elif message.get("sticker"):
                content_type = "sticker"
            elif message.get("photo"):
                content_type = "photo"
            elif message.get("video") or message.get("video_note"):
                content_type = "video"
            elif message.get("document"):
                content_type = "document"
            elif message.get("animation"):
                content_type = "gif"
            elif message.get("location"):
                content_type = "location"
            elif message.get("contact"):
                content_type = "contact"
            else:
                content_type = None

            if content_type and not is_authorized:
                logger.warning(
                    "Unauthorized access: user_id=%s username=%s chat_id=%s media=%s",
                    user_id,
                    username,
                    chat_id,
                    content_type,
                )
                return
            if content_type:
                # ── Audio FILE: an info card + actions, not a spoken command ──────
                # A voice note is someone talking TO the bot, so its transcript is fed
                # to the agent. A music/audio file someone shares is not an
                # instruction — transcribing it into the pipeline would make the bot
                # answer a song. `_handle_audio_file_message` has always drawn that
                # card (Transcribe · Identify · Info · Dismiss) and NOTHING EVER
                # CALLED IT: the only references were its own definition and a test
                # that rebuilt the button rows by hand instead of invoking it. So
                # every .mp3/.wav landed on the generic ack — "can't read files
                # through Telegram yet" — with the feature sitting right there.
                audio_file = _audio_file_payload(message)
                if audio_file is not None:
                    await self._handle_audio_file_message(chat_id, audio_file, message_id)
                    return
                # ── Voice: full STT pipeline ──────────────────────────────────
                if content_type == "voice" and HAS_VOICE:
                    from navig.gateway.channels.telegram_extensions import is_enabled

                    # The Voice extension's promise covers transcription, not only
                    # /voiceon and /voiceoff — off means the note is not transcribed.
                    if not is_enabled("voice"):
                        if not is_group and chat_id:
                            await self.send_message(
                                chat_id,
                                _tr("tg.main.voice_off"),
                                parse_mode=None,
                            )
                        return
                    voice_data = message.get("voice") or message.get("audio")
                    text, _voice_lang = await self._transcribe_voice_message(
                        chat_id, is_group, voice_data
                    )
                    if not text:
                        return  # transcription failed; error already sent
                    # text is now the transcript — fall through to pipeline
                # ── Photo: vision analysis pipeline ───────────────────────
                elif content_type == "photo":
                    # A bare photo gets an AGENT TURN too: fall through with a
                    # synthetic instruction as `text`; the OCR itself is captured
                    # into photo_result at the unified vision site below and
                    # delivered as metadata["photo_context"] — never as `text`
                    # (OCR in `text` would hit ACT/CODE classification, slash
                    # hijack, appointments, the NL command gate). Vision runs
                    # AFTER the courrier gate below, so `mailroom.photos:
                    # courrier` owns every bare photo and is never double-handled.
                    # Groups: the mention gate below decides whether a reply
                    # happens. When that gate is NOT in force (sessions off /
                    # bot username not yet known) keep the old bubble-only
                    # behaviour so no group photo ever triggers an unprompted
                    # reply.
                    if is_group and not (
                        HAS_SESSIONS and getattr(self, "_bot_username", "")
                    ):
                        await self._handle_photo_vision(chat_id, user_id, is_group, message)
                        return
                    bare_photo = True
                    text = _BARE_PHOTO_TEXT
                    # fall through to the pipeline (same shape as the voice branch)
                else:
                    logger.debug(
                        "Non-text message (%s) from user %s — skipping",
                        content_type,
                        user_id,
                    )
                    # A shared location is a place, not a thing we "can't do much with":
                    # the pin carries coordinates (and a venue's name and address), so it
                    # gets a card with the map and the numbers. Everything else keeps the
                    # one-line acknowledgement below.
                    if content_type == "location" and not is_group and chat_id:
                        try:
                            from navig.telegram import (  # noqa: PLC0415
                                card_transport,
                                location_card,
                            )

                            _loc = message.get("location") or {}
                            _venue = message.get("venue") or {}
                            _card = location_card.location_card(
                                lat=_loc.get("latitude"),
                                long=_loc.get("longitude"),
                                accuracy=_loc.get("accuracy") or 0,
                                live_period=int(_loc.get("live_period") or 0),
                                horizontal_accuracy=_loc.get("horizontal_accuracy") or 0,
                                venue_title=_venue.get("title") or "",
                                venue_address=_venue.get("address") or "",
                            )
                            if await card_transport.send_card(self, chat_id, _card):
                                return
                        except Exception as exc:  # noqa: BLE001 — fall back to the ack
                            logger.debug("location card failed, falling back: %s", exc)

                    # Only acknowledge in DMs, not in groups
                    if not is_group and chat_id:
                        ack = {
                            "voice": "can't process voice messages yet — try typing it out?",
                            "sticker": random.choice(["👀", "😄", "nice one"]),
                            "video": "video processing isn't wired up yet.",
                            "document": "can't read files through Telegram yet. try uploading via the deck.",
                            "gif": random.choice(["😄", "ha"]),
                            "location": "noted — but I can't do much with locations yet.",
                            "contact": "got it, but contact handling isn't set up.",
                        }.get(content_type, "got something I can't process yet.")
                        await self.send_message(chat_id, ack, parse_mode=None)
                    return
            # If we can't identify it and there's no text, just ignore
            if not text:
                return

        # A text file sent with the caption `/read` is a bedtime story, not a document to
        # analyse: it is read aloud, in parts, by navig.telegram.read_actions. A DM gesture
        # only — and checked here, before any document handling, so the file is never
        # offered to a model first. (A chapter cannot be pasted: a message is capped at
        # 4096 characters, which is why the file is the way in for a long text.)
        if is_authorized and not is_group and message.get("document"):
            from navig.telegram import read_actions

            if read_actions.wants_read(message):
                await read_actions.handle_document(self, chat_id, user_id, message)
                return

        # A photographed LETTER is not a picture to describe: `/courrier` as the caption
        # (or `mailroom.photos: courrier` for every bare photo) files it into the paperwork
        # space with local OCR — and must be decided BEFORE the vision branches below, or
        # the page goes to a cloud vision model first. Only DMs: a group photo is not mail.
        if is_authorized and not is_group and (message.get("photo") or message.get("document")):
            from navig.gateway.channels.telegram_courrier import (
                handle_courrier_intake,
                wants_intake,
            )

            if wants_intake(message):
                from navig.gateway.channels.telegram_extensions import (
                    disabled_notice,
                    is_enabled,
                )

                # Paper mail switched off: answer, and do NOT fall through to the
                # vision branches — the operator asked for a letter to be filed
                # locally, never for it to be sent to a cloud vision model.
                if not is_enabled("paperwork"):
                    await self.send_message(
                        chat_id, disabled_notice("courrier"), parse_mode=None
                    )
                    return
                await handle_courrier_intake(self, chat_id, user_id, message)
                return

        # Use caption as text for media with captions (photos, videos with text)
        # photo_result carries the OCR/description forward so the AGENT sees the
        # photo's content — without it the model only ever receives the caption
        # and answers "I don't know what subscription/date you mean" while the
        # OCR bubble sits right above it in the chat. One unified site for BOTH
        # photo paths (photo_result/bare_photo are declared above the non-text
        # branch; the courrier gate above runs first so `mailroom.photos:
        # courrier` owns bare photos before any cloud vision call).
        if is_authorized and message.get("photo") and (
            bare_photo or (not text and message.get("caption"))
        ):
            try:
                photo_result = await self._handle_photo_vision(
                    chat_id, user_id, is_group, message
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Photo analysis failed: %s", exc)
        if bare_photo and (
            photo_result is None
            or not (photo_result.ocr_text or photo_result.description)
        ):
            # Vision produced nothing usable — the failure bubble already told
            # the user; an agent turn would have nothing to read.
            return
        if not text and message.get("caption"):
            text = message.get("caption", "")

        # Media captions are conversational payloads for media flows and should
        # not be consumed by pending API-key intake handlers.
        is_media_caption = bool(message.get("caption")) and not bool(message.get("text"))

        # Check if replying to a bot message
        is_reply_to_bot = False
        if reply_to_msg:
            reply_from = reply_to_msg.get("from", {})
            is_reply_to_bot = reply_from.get("is_bot", False)

        # ── Access control ──
        # When require_auth is True (default), only listed users get through.
        # An empty allowed_users list with require_auth = deny everyone.
        # (is_authorized was decided above, before any media handling.)
        if not is_authorized:
            logger.warning(
                "Unauthorized access: user_id=%s username=%s chat_id=%s text=%.60s",
                user_id,
                username,
                chat_id,
                (text or "")[:60],
            )
            if not is_group:
                # ── Decoy mode: playful non-actionable response ──
                if HAS_DECOY and text:
                    try:
                        await self.send_typing(chat_id)
                        decoy_text = generate_decoy(user_id, text)
                        await self.send_message(
                            chat_id,
                            decoy_text,
                            parse_mode=None,
                        )
                    except Exception as e:
                        logger.debug("Decoy responder error: %s", e)
            return

        # ── A card waiting for a text reply (e.g. a rejection reason) ─────────
        # After access control, so an unauthorised sender can never fill the slot.
        # A card press asks for a reason because a button cannot; the next plain
        # text message is that reason, and the card edits itself with the outcome.
        # A slash command cancels the prompt (consume_reply returns False), so
        # typing /status never becomes a rejected draft.
        if text and message.get("text"):
            try:
                from navig.telegram import cards as _card_actions

                if await _card_actions.consume_reply(self, message):
                    return
            except Exception as _card_reply_exc:  # noqa: BLE001
                logger.warning("card reply hook errored, falling through: %s", _card_reply_exc)

        # ── Reply-keyword actions (replaced emoji reactions) ────────────────────
        # Reply to a message with a bare keyword (translate/summarize/explain/
        # context/save/refine/pin/tiktok) → run that action on the replied-to
        # message. The portable action trigger that works where reactions never did
        # (reactions aren't delivered in business chats and the old reaction mixin
        # was never even bound). Intercept BEFORE normal dispatch so "summarize"
        # isn't sent to the chat model; any failure falls through to normal handling.
        if reply_to_message_id:
            self._note_feed_touched(chat_id, reply_to_message_id)
        if reply_to_msg and text and reply_to_message_id:
            try:
                from navig.telegram import reply_actions as _rk

                _rk_action, _rk_arg = _rk.parse(text)
                # With the owning extension off, a bare reply of "summarize" is
                # just a word — fall through to ordinary chat rather than
                # answering with a refusal.
                if _rk_action:
                    from navig.gateway.channels.telegram_extensions import (
                        action_enabled as _act_ok,
                    )

                    if not _act_ok(_rk_action):
                        _rk_action = None
                if _rk_action:
                    logger.info(
                        "reply-keyword action %r (arg=%r) on message %s (chat %s)",
                        _rk_action, _rk_arg, reply_to_message_id, chat_id,
                    )
                    if await _rk.run_bot_reply(
                        self,
                        action=_rk_action,
                        chat_id=chat_id,
                        user_id=user_id,
                        reply_to_msg=reply_to_msg,
                        reply_to_message_id=reply_to_message_id,
                        is_group=is_group,
                        arg=_rk_arg,
                    ):
                        return
            except Exception as _rk_exc:  # noqa: BLE001
                logger.warning("reply-keyword action errored, falling through: %s", _rk_exc)

        # ── TikTok link → metadata card + Download / Analyse buttons ────────────
        # Sharing a bare TikTok link with the bot gets the card the business layer
        # has always sent, in your own chat: title/author/stats plus ⬇️ Download and
        # 🔍 Analyse. Without this hook the link reached the chat model instead,
        # which has no fetch tool for it and can only answer "can't open external
        # links". DM-only (never groups → no spam), owns the message so the agent
        # doesn't also answer, no-op unless the message is essentially just the
        # link, and gated by the same `download` policy as every other TikTok
        # action. Opt out with telegram.tiktok_cards.enabled.
        if text and not is_group:
            try:
                from navig.gateway.channels.telegram_extensions import is_enabled
                from navig.telegram import tiktok_actions as _tt_actions

                if is_enabled("media") and await _tt_actions.offer_card_dm(
                    self, chat_id, message_id, text, user_id=user_id
                ):
                    return
            except Exception as _tt_exc:  # noqa: BLE001
                logger.debug("tiktok offer_card_dm skipped: %s", _tt_exc)

        # ── Music link → cross-platform links (song.link) ───────────────────────
        # A bare music-service link (Spotify/Apple/Deezer/…) in a 1:1 chat gets the
        # same track on every platform. DM-only (never groups → no spam), owns the
        # message so the agent doesn't also answer, and a no-op unless the message is
        # essentially just the link. Optional via telegram.music_links.enabled.
        if text and not is_group:
            try:
                from navig.gateway.channels.telegram_extensions import is_enabled
                from navig.telegram import music_actions

                if is_enabled("media") and await music_actions.offer_links(self, chat_id, message_id, text):
                    return
            except Exception as _ml_exc:  # noqa: BLE001
                logger.debug("music offer_links skipped: %s", _ml_exc)

        # Session management
        session = None
        auto_state = None
        auto_active_in_chat = False
        auto_persona = ""
        try:
            from navig.store.runtime import get_runtime_store

            auto_state = get_runtime_store().get_ai_state(user_id)
            if auto_state and auto_state.get("session_expired"):
                state_chat_id = auto_state.get("chat_id")
                if state_chat_id is None or int(state_chat_id) == int(chat_id):
                    await self.send_message(
                        chat_id,
                        _tr("tg.main.session_expired"),
                        parse_mode=None,
                    )
            if auto_state and auto_state.get("mode") == "active":
                from navig.gateway.channels.telegram_extensions import is_enabled

                state_chat_id = auto_state.get("chat_id")
                # AI autopilot switched off stops a mode that was ALREADY active, not
                # only the commands that start it: no mention-gate bypass, no auto-reply.
                if (
                    state_chat_id is not None
                    and int(state_chat_id) == int(chat_id)
                    and is_enabled("autopilot")
                ):
                    auto_active_in_chat = True
                    auto_persona = str(auto_state.get("persona") or "")
        except Exception as e:
            logger.debug("Unable to read ai_state for user %s: %s", user_id, e)

        pre_start_last_active: str | None = None
        if HAS_SESSIONS:
            session_manager = get_session_manager()
            session = session_manager.get_session(chat_id, user_id, is_group)
            if session is not None and not is_group and text.strip().lower() == "/start":
                pre_start_last_active = str(getattr(session, "last_active", "") or "")

            # Mention gating for groups
            if is_group and hasattr(self, "_bot_username"):
                if auto_active_in_chat:
                    logger.debug(
                        "Bypassing mention gate due to active auto mode in chat %s",
                        chat_id,
                    )
                else:
                    mention_gate = get_mention_gate(self._bot_username)
                    should_respond = mention_gate.should_respond(
                        text=text,
                        user_id=user_id,
                        is_group=is_group,
                        is_reply_to_bot=is_reply_to_bot,
                        session=session,
                        reply_to_message_id=reply_to_message_id,
                    )

                    if not should_respond:
                        logger.debug("Skipping group message (no mention): %s", text[:50])
                        return

                    # Strip mention from text
                    text = mention_gate.strip_mention(text)

            # Record user message in session
            session = session_manager.add_user_message(
                chat_id=chat_id,
                user_id=user_id,
                text=text,
                message_id=message_id,
                reply_to=reply_to_message_id,
                is_group=is_group,
                username=username,
            )

        # Build message object
        telegram_msg = TelegramMessage(
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            text=text,
            message_id=message_id,
            is_group=is_group,
            reply_to_message_id=reply_to_message_id,
        )

        # Add session context to metadata
        metadata = telegram_msg.to_metadata()
        if photo_result is not None:
            # Plain-text block; the TALK/REASON handlers prepend it to the LLM
            # message only — never to `text` (mode/act/tiktok gates and the
            # session store must keep seeing the clean caption).
            _photo_block = self._compose_photo_context_block(photo_result)
            if _photo_block:
                metadata["photo_context"] = _photo_block
        if session:
            metadata["session_key"] = session.session_key
            if (getattr(session, "metadata", None) or {}).get("incognito"):
                # /incognito: a fresh, memory-less conversation — no earlier turns
                # as context, no recall, nothing saved (see channel_router).
                metadata["incognito"] = True
                metadata["context_messages"] = []
            else:
                metadata["context_messages"] = session.get_context_messages(limit=10)
            try:
                import time as _time
                try:
                    from navig.config import get_config_manager as _get_cfg_tlang
                    _lang_max_age = float(
                        _get_cfg_tlang().get(
                            "telegram.language_cache_max_age_hours", 12
                        ) or 12
                    ) * 3600
                except Exception:
                    _lang_max_age = 12 * 3600  # fallback: 12 h
                persisted_lang = session_manager.get_session_metadata(
                    chat_id,
                    user_id,
                    "last_detected_language",
                    default="",
                    is_group=is_group,
                )
                persisted_lang_ts = session_manager.get_session_metadata(
                    chat_id,
                    user_id,
                    "last_detected_language_ts",
                    default=0.0,
                    is_group=is_group,
                )
                _lang_age = _time.time() - float(persisted_lang_ts or 0)
                # Only treat as stale when a real timestamp was stored.
                # persisted_lang_ts == 0 / None means "no timestamp recorded yet"
                # (not "set at Unix epoch"), so we allow it through.
                _lang_is_stale = bool(persisted_lang_ts) and _lang_age >= _lang_max_age
                if persisted_lang and not _lang_is_stale:
                    metadata["last_detected_language"] = str(persisted_lang).strip().lower()
                elif persisted_lang and _lang_is_stale:
                    logger.debug(
                        "Ignoring stale language hint '%s' (%.1f h old)",
                        persisted_lang, _lang_age / 3600,
                    )
            except Exception as e:
                logger.debug("Could not load persisted language metadata: %s", e)
        if auto_active_in_chat:
            metadata["auto_reply_active"] = True
            if auto_persona:
                metadata["auto_reply_persona"] = auto_persona
        if _voice_lang:
            normalized_voice_lang = str(_voice_lang).strip().lower()
            metadata["detected_language"] = normalized_voice_lang
            if session:
                try:
                    import time as _time_v
                    session_manager.set_session_metadata(
                        chat_id,
                        user_id,
                        "last_detected_language",
                        normalized_voice_lang,
                        is_group=is_group,
                        username=username,
                    )
                    session_manager.set_session_metadata(
                        chat_id,
                        user_id,
                        "last_detected_language_ts",
                        _time_v.time(),
                        is_group=is_group,
                        username=username,
                    )
                except Exception as e:
                    logger.debug("Could not persist voice language metadata: %s", e)

        # Dispatch to handler
        if self.on_message:
            try:
                # ── Parse tier override from /big /small /coder prefix ──
                tier_override = ""
                clean_text = text
                stripped_text = text.strip()
                is_slash_command = stripped_text.startswith("/")
                word_count = len(stripped_text.split())
                for prefix, tier in (
                    ("/big ", "big"),
                    ("/small ", "small"),
                    ("/coder ", "coder_big"),
                ):
                    if text.lower().startswith(prefix):
                        tier_override = tier
                        clean_text = text[len(prefix) :].strip()
                        break

                # Apply persistent user preference if no per-message override.
                # "noai" is one-shot: consume and clear it after first use.
                if not tier_override:
                    pref_tier = self._get_user_tier_pref(chat_id, user_id, is_group=is_group)
                    if pref_tier == "noai" and is_slash_command:
                        pref_tier = ""
                    tier_override = pref_tier
                    if pref_tier == "noai" and not is_slash_command:
                        self._user_model_prefs.pop(user_id, None)

                if tier_override:
                    metadata["tier_override"] = tier_override

                # ── Inject session tier overrides for routing ──
                # These are set by /provider_hybrid and consumed by the
                # UnifiedRouter to override provider+model per tier
                # without touching durable config.
                if session and HAS_SESSIONS:
                    try:
                        from navig.gateway.channels.telegram_sessions import (
                            get_session_manager as _get_so_mgr,
                        )

                        _so_mgr = _get_so_mgr()
                        # (chat_id, user_id, is_group) — a Session object was being passed
                        # as `chat_id` with `user_id` missing entirely, so this raised and
                        # the per-tier routing overrides never reached the router.
                        _all_so = _so_mgr.get_all_session_overrides(
                            chat_id, user_id, is_group=is_group
                        )
                        if _all_so:
                            _tier_map: dict[str, dict[str, str]] = {}
                            for _t in ("small", "big", "coder_big"):
                                _p = _all_so.get(f"tier_{_t}_provider", "")
                                _m = _all_so.get(f"tier_{_t}_model", "")
                                if _p or _m:
                                    _tier_map[_t] = {"provider": _p, "model": _m}
                            if _tier_map:
                                metadata["session_tier_overrides"] = _tier_map
                    except Exception:  # noqa: BLE001
                        pass  # best-effort; session overrides are optional

                # Decision-model brief (`navig decider`, shadow-only): ONE Clef call that
                # answers what the classifiers below each decide on their own. Starts in
                # the background and returns at once — updates are handled one at a time,
                # so nothing here may make the bot wait. A no-op while the use is off.
                if not is_slash_command:
                    from navig.agent import message_brief

                    message_brief.start(chat_id, message_id, text)

                # First in the chain because it is the most specific: it fires only
                # for a reply to one known message id, so it can never shadow a
                # prompt any later handler is waiting for.
                if not bare_photo and await self._handle_pending_journal_input(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=reply_to_message_id,
                    # A voice note reaches here already transcribed: the voice
                    # branch above replaces `text` with the transcript and falls
                    # through, so dictating the day's entry works with no extra
                    # plumbing — it only needs to be recorded as dictation.
                    dictated=bool(message.get("voice")),
                ):
                    return
                # Same shape and the same reason: it fires only for a reply to
                # the one message id the weigh-in prompt recorded, so a bare
                # "87.4" sent at any other moment stays an ordinary message.
                if not bare_photo and await self._handle_pending_body_input(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=reply_to_message_id,
                ):
                    # The typed answer ("125") is part of the check-in too: a bot may
                    # delete incoming messages in a private chat, so it goes with the
                    # prompt and the receipt when the day is tidied.
                    from navig.telegram import chat_tidy

                    chat_tidy.note(message, routine=True, kind="body")
                    return
                # Check-ins (pills: "what time did you take it?") — the same
                # exact-message-id rule, keyed per prompt so several questions
                # can be open at once without overwriting each other.
                if not bare_photo and await self._handle_pending_checkin_input(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=reply_to_message_id,
                ):
                    return
                # A bare photo's synthetic text must never be swallowed as the
                # answer to an open prompt (an API key, an eve/nl/intake reply).
                if not is_media_caption and not bare_photo:
                    if await self._handle_pending_api_key_input(
                        chat_id=chat_id,
                        user_id=user_id,
                        text=text,
                    ):
                        return
                if not bare_photo and await self._handle_eve_pending_reply(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=text,
                ):
                    return
                if not bare_photo and await self._handle_nl_pending_reply(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=text,
                ):
                    return
                if not bare_photo and await self._handle_intake_reply(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=text,
                ):
                    return
                # An appointment ("lundi 26 octobre 2026 à 10h30 …") is SAVED with
                # reminders before any model sees it. Without this the LLM answered
                # "Rendez-vous noté" with nothing noted — it has no task tools here.
                # A bare photo's constant text can never be an appointment (and its
                # OCR must not be either — screenshot dates are not bookings).
                if not is_slash_command and not bare_photo:
                    from navig.telegram import appointments

                    if await appointments.maybe_capture(
                        self,
                        chat_id=chat_id,
                        user_id=user_id,
                        message_id=message_id,
                        text=text,
                        is_group=is_group,
                    ):
                        return
                # Plugin natural-language intents (`telegram:message` hook). A capability
                # plugin answers a phrase it owns here — "dim the screens" — before the
                # fuzzy registry resolver and before a model turn. Short messages are
                # included on purpose: the resolver below skips 1-2 word turns, but a
                # device command is often exactly that. A handler that does not cancel
                # has not spoken, so the message continues unchanged.
                if not is_slash_command and not bare_photo:
                    try:
                        from navig.gateway.channels.plugin_text_intents import (
                            try_handle_plugin_text_intents,
                        )

                        if await try_handle_plugin_text_intents(
                            self,
                            text=text,
                            chat_id=chat_id,
                            user_id=user_id,
                            metadata=metadata,
                            is_group=is_group,
                        ):
                            return
                    except Exception as _plugin_exc:  # noqa: BLE001 — never block chat
                        logger.debug("plugin text intents skipped: %s", _plugin_exc)
                # NL command intent detection: skip for very short messages (1-2
                # words) — genuine NL command intents ("set reminder", "run disk
                # check") always use 3+ words; single-word and two-word casual
                # turns avoid 3 serial async store round-trips here.
                # Exception: media captions are already context-rich and should
                # still pass NL intent resolution even when short.
                # A bare photo's constant never qualifies either way (belt and
                # suspenders: the registry contains everyday words like "photo").
                if (
                    not is_slash_command
                    and not bare_photo
                    and (word_count >= 3 or is_media_caption)
                ):
                    if await self._handle_natural_language_request(
                        chat_id=chat_id,
                        user_id=user_id,
                        text=text,
                        is_group=is_group,
                        username=username,
                        metadata=metadata,
                    ):
                        return
                # ── Slash command routing ──
                cmd = stripped_text.lower()

                # Disabled-commands gate: reject if user has turned this command off in
                # the Deck. Locked commands (start/help/settings/status/extensions)
                # bypass BOTH this gate and the extension gate below.
                if cmd.startswith("/"):
                    # bare_command() splits on ANY whitespace, exactly as the registry
                    # dispatch does: a space-only split read `/run<newline>id` as one
                    # token, missed both switches, and the dispatcher still ran `/run`.
                    from .telegram_commands import bare_command

                    _cmd_bare = bare_command(cmd)
                    # Forum topic routing (opt-in: telegram.forum_routing_enabled). Resolved
                    # here, before either the registry path or the CLI path, so every send
                    # that follows for this command lands in its topic. The mixin returns
                    # None for every "no" -- disabled, not a forum, unmapped command -- and
                    # None means "General", i.e. exactly today's behaviour.
                    if _cmd_bare and HAS_FORUM:
                        try:
                            _FORUM_THREAD.set(
                                await self._get_thread_for_command(_cmd_bare, chat_id)
                            )
                        except Exception as _fx:  # noqa: BLE001 -- routing must never block a reply
                            logger.debug("forum routing skipped for /%s: %r", _cmd_bare, _fx)
                    # Sits above every dispatch path below — the hardcoded commands,
                    # the dynamic registry dispatch and the cli_template route — so one
                    # check covers all three.
                    if _cmd_bare and await self._reject_switched_off_command(
                        chat_id, _cmd_bare
                    ):
                        return
                    # The bare first token, with any @botname suffix dropped. Exact
                    # matches below use it so `/skills` is not `/skill` and
                    # `/status@MyBot` is still `/status`.
                    if _cmd_bare:
                        _parts = cmd.split(None, 1)
                        cmd = f"/{_cmd_bare}" + (f" {_parts[1]}" if len(_parts) > 1 else "")

                if cmd == "/status":
                    await self._handle_status(chat_id, user_id)
                    return
                if cmd == "/start":
                    await self._handle_start(
                        chat_id,
                        username,
                        user_id=user_id,
                        prior_last_active=pre_start_last_active,
                    )
                    return
                if cmd == "/help" or cmd.startswith("/help "):
                    _help_topic = cmd[len("/help "):].strip() if cmd.startswith("/help ") else None
                    await self._handle_help(chat_id, topic=_help_topic)
                    return
                if cmd == "/briefing":
                    await self._handle_briefing(chat_id, user_id, metadata)
                    return
                if cmd == "/deck":
                    await self._handle_deck(chat_id)
                    return
                if cmd == "/ping":
                    await self._handle_ping(chat_id, user_id)
                    return
                if cmd == "/debug":
                    await self._handle_debug(chat_id)
                    return
                if cmd == "/trace":
                    await self._handle_trace_cmd(chat_id=chat_id, user_id=user_id, text=text)
                    return

                # ── /restart: daemon (systemd) vs container (docker) ──
                if cmd.startswith("/restart"):
                    await self._handle_restart_cmd(
                        chat_id=chat_id,
                        user_id=user_id,
                        text=text,
                        metadata=metadata,
                    )
                    return

                # Exact command, not a prefix: `/skills` is not `/skill`.
                if cmd == "/skill" or cmd.startswith("/skill "):
                    await self._handle_skill_cmd(
                        chat_id=chat_id,
                        user_id=user_id,
                        text=text,
                        metadata=metadata,
                    )
                    return

                # ── Dynamic Registry Dispatch ──
                if cmd.startswith("/") and await self._dispatch_registry_command(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=text,
                    username=username,
                    metadata=metadata,
                    is_group=is_group,
                    session=session,
                ):
                    return

                # ── Commands that moved to the Mini App ──
                # Before the AI fallback: a bare `/models` used to reach the model as
                # chat and get an improvised answer. `/big <text>` is still a one-shot
                # tier prefix (parsed above); only the bare word gets the pointer.
                if cmd.startswith("/") and await self._reply_moved_command(
                    chat_id, cmd, is_group=is_group
                ):
                    return

                # ── Server / infra commands → navig CLI ──
                cli_result = self._match_cli_command(text.strip())
                if cli_result:
                    await self._handle_cli_command(chat_id, user_id, metadata, cli_result)
                    return

                # ── One-shot raw/no-AI route ──
                if metadata.get("tier_override") == "noai":
                    stripped_text = clean_text.strip()
                    noai_cmd = self._match_cli_command(stripped_text)
                    if noai_cmd:
                        await self._handle_cli_command(chat_id, user_id, metadata, noai_cmd)
                        return

                    if stripped_text.lower().startswith("navig "):
                        await self._handle_cli_command(
                            chat_id,
                            user_id,
                            metadata,
                            stripped_text[6:].strip(),
                        )
                        return

                    await self.send_message(
                        chat_id,
                        _tr("tg.main.no_ai_expects_cmd"),
                        parse_mode="HTML",
                    )
                    return

                # ── Cinematic mode dispatch ──
                # Fire one typing indicator immediately before mode dispatch —
                # gives the user instant visual feedback (~1 Telegram RTT) while
                # classify_mode() and the LLM call are warming up.
                # _keep_typing (started inside _stream_reply) carries it forward
                # until the first streamed token lands.
                await self.send_typing(chat_id)
                await self._dispatch_by_mode(
                    tg_msg=telegram_msg,
                    clean_text=clean_text,
                    chat_id=chat_id,
                    user_id=user_id,
                    metadata=metadata,
                    session=session,
                    session_manager=session_manager if HAS_SESSIONS else None,
                    is_group=is_group,
                )

            except Exception as e:
                import traceback

                logger.error("Message handler error: %s\n%s", e, traceback.format_exc())
                # Friendly error — no robotic entity-speak
                err_text = _tr(
                    random.choice(
                        ["tg.mainx.err_sorry", "tg.mainx.err_oops", "tg.mainx.err_problem"]
                    ),
                    error=e,
                )
                await self.send_message(chat_id, err_text, parse_mode=None)

        else:
            # on_message handler not configured — respond contextually instead
            # of silently dropping the message (fixes #36).
            # Slash commands that provide guidance (/help, /start) don't need AI;
            # respond with useful info so users aren't left wondering what happened.
            _cmd = (text or "").strip().split()[0].lower() if text else ""
            if _cmd == "/help":
                await self.send_message(
                    chat_id,
                    _tr("tg.main.fallback_help"),
                    parse_mode=None,
                )
            elif _cmd == "/start":
                await self.send_message(
                    chat_id,
                    _tr("tg.main.ai_not_configured_start"),
                    parse_mode=None,
                )
            elif _cmd.startswith("/"):
                await self.send_message(
                    chat_id,
                    _tr("tg.main.cmd_unavailable_no_ai"),
                    parse_mode=None,
                )
            else:
                await self.send_message(
                    chat_id,
                    _tr("tg.main.ai_not_configured"),
                    parse_mode=None,
                )

    async def _keep_typing(self, chat_id: int, interval: float = 4.0, max_duration: float = 120.0):
        """Re-send 'typing' indicator every ``interval`` seconds until cancelled or timeout.

        Args:
            chat_id: Telegram chat ID.
            interval: Seconds between typing indicator refreshes.
            max_duration: Maximum seconds to keep typing (safety limit).
        """
        try:
            elapsed = 0.0
            while elapsed < max_duration:
                await self.send_typing(chat_id)
                await asyncio.sleep(interval)
                elapsed += interval
            logger.debug(
                "Typing indicator timed out after %.0fs for chat %s", max_duration, chat_id
            )
        except asyncio.CancelledError:
            pass  # task cancelled; expected during shutdown

    async def _keep_recording(
        self, chat_id: int, interval: float = 4.0, max_duration: float = 120.0
    ):
        """Re-send 'record_voice' chat action every ``interval`` seconds until cancelled or timeout.

        Used during voice-message download + transcription so the user sees a
        microphone / audio-processing indicator instead of silence or a typing
        bubble.  Cancel the returned task once transcription finishes.

        Args:
            chat_id: Telegram chat ID.
            interval: Seconds between indicator refreshes.
            max_duration: Maximum seconds to keep recording indicator (safety limit).
        """
        try:
            elapsed = 0.0
            while elapsed < max_duration:
                await self._api_call(
                    "sendChatAction", {"chat_id": chat_id, "action": "record_voice"}
                )
                await asyncio.sleep(interval)
                elapsed += interval
            logger.debug(
                "Recording indicator timed out after %.0fs for chat %s", max_duration, chat_id
            )
        except asyncio.CancelledError:
            pass  # task cancelled; expected during shutdown

    # ── Cinematic mode dispatcher ───────────────────────────────────────────

    async def _resolve_depth(self, clean_text: str) -> tuple[str, str]:
        """Decide whether a message deserves the deep (research) or quick tier.

        Heuristics first (free, <1ms). Only a genuinely ambiguous verdict
        consults the cheap cached LLM classifier (~$0.00003, ~300ms, 1h cache),
        and even that never blocks a reply — any failure falls back to the
        heuristic. Bias is toward "deep": a needless escalation costs a few
        seconds, a missed one costs a shallow answer.

        Returns ``(depth, source)`` — source is a short human-readable trace of
        HOW the decision was made (e.g. ``"heuristic 0.90"`` / ``"llm MEDIUM"``),
        surfaced in the debug X-ray so the operator can see the reasoning.
        """
        if not HAS_CLASSIFIER:
            return "quick", "no-classifier"
        try:
            depth, confidence = classify_depth(clean_text)
        except Exception as exc:  # noqa: BLE001
            logger.debug("classify_depth failed, defaulting quick: %s", exc)
            return "quick", "error"

        if confidence >= DEPTH_CONFIDENCE_THRESHOLD:
            return depth, f"heuristic {confidence:.2f}"

        # Low confidence — ask the cached LLM tier classifier for a second
        # opinion. SIMPLE → quick; anything heavier → deep.
        try:
            from navig.agent.router.llm_classifier import classify_by_llm

            tier = await classify_by_llm(clean_text)
            return ("quick" if tier == "SIMPLE" else "deep"), f"llm {tier}"
        except Exception as exc:  # noqa: BLE001
            logger.debug("LLM depth fallback skipped: %s", exc)
            return depth, f"heuristic {confidence:.2f} (llm-unavailable)"

    async def _dispatch_by_mode(
        self,
        tg_msg,
        clean_text: str,
        chat_id: int,
        user_id: int,
        metadata: dict,
        session,
        session_manager,
        is_group: bool,
    ) -> None:
        """Classify intent mode and route to the appropriate handler."""
        # System-monitoring intent shortcut: catch free-text queries like
        # "run disk check" or "show memory usage" and route them directly to
        # the dedicated handler, bypassing the LLM pipeline entirely.  This
        # prevents the ACT → search → empty-results → hallucination path.
        from navig.agent import message_brief

        _brief_msg = metadata.get("message_id")
        if HAS_CLASSIFIER:
            _sys_cmd = _match_system_intent(clean_text)
            message_brief.note(chat_id, _brief_msg, "system_intent", _sys_cmd or "none")
            if _sys_cmd is not None:
                handler = getattr(self, f"_handle_{_sys_cmd}_cmd", None)
                if handler is not None:
                    import inspect

                    sig = inspect.signature(handler)
                    kwargs: dict = {"chat_id": chat_id}
                    if "user_id" in sig.parameters:
                        kwargs["user_id"] = user_id
                    if "metadata" in sig.parameters:
                        kwargs["metadata"] = metadata
                    if "text" in sig.parameters:
                        kwargs["text"] = clean_text
                    await handler(**kwargs)
                    return
                # Fallback: CLI template via registry
                _cli = self._match_cli_command(f"/{_sys_cmd}")
                if _cli:
                    await self._handle_cli_command(chat_id, user_id, metadata, _cli)
                    return

        if HAS_CLASSIFIER:
            mode = classify_mode(clean_text)
            entity_signal = _has_entity_signal(clean_text)
        else:
            mode = "TALK"
            entity_signal = False

        # Depth is orthogonal to mode: it decides how hard the brain works, not
        # which handler runs. A real information question ("info about Fight Club")
        # is answered by the desktop-grade research tier; chit-chat stays on the
        # fast small tier. A TALK-classified message that is actually a question
        # about something is promoted to REASON so it gets grounded, not answered
        # from a small model's memory — this is the "auto-escalate by intent" the
        # owner asked for.
        depth = "quick"
        depth_source = ""
        if HAS_CLASSIFIER and mode not in ("ACT", "CODE"):
            depth, depth_source = await self._resolve_depth(clean_text)
            metadata = {**metadata, "answer_depth": depth}
            if depth == "deep" and mode == "TALK":
                mode = "REASON"
            message_brief.note(chat_id, _brief_msg, "depth", depth)
        if HAS_CLASSIFIER:
            message_brief.note(chat_id, _brief_msg, "mode", mode)

        # Send-side decision block for the debug X-ray (rendered only in debug mode).
        metadata = {
            **metadata,
            "_debug_send_info": {
                "mode": mode,
                "depth": depth,
                "depth_source": depth_source,
                "language": metadata.get("detected_language")
                or metadata.get("last_detected_language")
                or "",
            },
        }

        if mode == "ACT" and HAS_RENDERER:
            await self._handle_act(
                clean_text,
                chat_id,
                user_id,
                metadata,
                session,
                session_manager,
                is_group,
            )
        elif mode == "CODE":
            await self._handle_code(
                clean_text,
                chat_id,
                user_id,
                metadata,
                session,
                session_manager,
                is_group,
            )
        elif mode == "REASON":
            # When structural named-entity signals are detected, inject a
            # language-agnostic grounding hint so the LLM acknowledges uncertainty
            # rather than confabulating. The hint is script-neutral — the model
            # will compose its response in whatever language the user wrote.
            if HAS_CLASSIFIER and entity_signal:
                metadata = {
                    **metadata,
                    "llm_hint": (
                        "If the user's message references a title, person, event, "
                        "or named entity that you cannot verify with certainty "
                        "from your training data, say so honestly rather than "
                        "inventing details."
                    ),
                }
            await self._handle_reason(
                clean_text,
                chat_id,
                user_id,
                metadata,
                session,
                session_manager,
                is_group,
                entity_signal=entity_signal,
            )
        else:
            await self._handle_talk(
                clean_text,
                chat_id,
                user_id,
                metadata,
                session,
                session_manager,
                is_group,
                entity_signal=entity_signal,
            )

    # ── Language persistence helper ──────────────────────────────────────

    def _persist_updated_language(
        self,
        metadata: dict,
        chat_id: int,
        user_id: int,
        session_manager,
        is_group: bool,
        username: str = "",
    ) -> None:
        """Persist agent-detected language back to the session store.

        The channel_router sets ``metadata["_updated_language"]`` when the
        conversational agent detects a language that differs from the value
        loaded from the session at the start of the turn.  We write it back
        so the next inbound message gets a fresh (non-stale) hint.
        """
        updated = (metadata.get("_updated_language") or "").strip()
        if not updated or session_manager is None:
            return
        try:
            import time as _time_u
            _uname = username or str(metadata.get("username", ""))
            session_manager.set_session_metadata(
                chat_id,
                user_id,
                "last_detected_language",
                updated,
                is_group=is_group,
                username=_uname,
            )
            session_manager.set_session_metadata(
                chat_id,
                user_id,
                "last_detected_language_ts",
                _time_u.time(),
                is_group=is_group,
                username=_uname,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not persist updated language metadata: %s", exc)

    async def _finalize_streamed_message(
        self,
        chat_id: int,
        placeholder_id: int,
        response: str,
        *,
        original_text: str = "",
        user_id: int = 0,
        is_group: bool = False,
        extra_krow: list | None = None,
        is_deep: bool = False,
    ) -> bool:
        """Edit the streamed placeholder INTO the final formatted reply.

        Keeps the very bubble the user watched stream as the answer, instead of
        deleting it and sending a fresh message. Returns True when the
        placeholder was used (the common single-message case); False when the
        reply needs the multi-message / oversized path so the caller can fall
        back to delete + _send_response. Mirrors _send_response's formatting.
        """
        try:
            text = self._strip_internal_tags(response)
            explore_qs: list[str] = []
            # No substring pre-check: the extractor's regex is the ONE definition of
            # the marker (case-insensitive, decorated, fullwidth colon…). A
            # case-sensitive `"EXPLORE_Q:" in text` gate here disagreed with it, so
            # `Explore_Q:` or `**EXPLORE_Q**:` was printed raw instead of as buttons.
            if HAS_KEYBOARDS:
                try:
                    from navig.gateway.channels.telegram_keyboards import (
                        extract_explore_questions,
                    )

                    text, explore_qs = extract_explore_questions(text)
                except Exception:  # noqa: BLE001
                    pass  # best-effort; never block the reply
            # What the voice reply reads: the visible answer, never the marker line.
            spoken = text
            # A block-rich reply (table / heading / divider / long quote) can't be
            # rendered inside an edited HTML bubble — Telegram HTML has no tables.
            # Signal the caller to delete the placeholder and route through
            # _send_response, which sends it via sendRichMessage (rich fallback→HTML).
            if self._rich_messages_enabled() and self._reply_is_block_rich(text):
                return False
            text = TelegramChannel._md_to_html(text)
            parts = None
            if HAS_TEMPLATES:
                try:
                    from navig.agent.proactive.user_state import get_user_state_tracker

                    verbosity = get_user_state_tracker().get_preference("verbosity", "normal")
                except Exception:  # noqa: BLE001
                    verbosity = "normal"
                fmt = enforce_response_limits(text, verbosity=verbosity, is_deep=is_deep)
                text = fmt.text
                parts = fmt.parts

            # Multi-part or oversized replies can't live in one editable message.
            if (parts and len(parts) > 1) or len(text) > 4000:
                return False

            keyboard = None
            if self._kb_builder:
                try:
                    keyboard = self._kb_builder.build(
                        ai_response=text,
                        user_message=original_text,
                        message_id=0,
                        explore_questions=explore_qs,
                    )
                except Exception as kb_err:  # noqa: BLE001
                    logger.debug("Keyboard build failed: %s", kb_err)
            if extra_krow:
                # `keyboard` here is a BARE list-of-rows (list[list[dict]]) from the
                # builder, or None — never a {"inline_keyboard": ...} markup dict. The
                # send helpers (edit_message/send_message) wrap it themselves. Append
                # extra_krow as one more row; wrapping it in a dict here made the helper
                # double-wrap it → Telegram 400 "inline_keyboard must be of type Array",
                # which left the "Thinking…" placeholder stuck forever on research replies.
                keyboard = [*keyboard, extra_krow] if keyboard else [extra_krow]

            # Edit in place. Try HTML; on parse rejection, retry plain.
            # ⚠ If BOTH edits fail, the bubble still shows the raw streamed partial —
            # unformatted, no buttons (and, before partials were scrubbed, the raw
            # `EXPLORE_Q: …` line). Report False so the caller deletes it and sends
            # the reply fresh through _send_response. The streamed partial always
            # ends in "…", so the final text can never be a "not modified" no-op.
            res = await self.edit_message(
                chat_id, placeholder_id, text, parse_mode="HTML", keyboard=keyboard
            )
            if res is None:
                res = await self.edit_message(
                    chat_id, placeholder_id, text, parse_mode=None, keyboard=keyboard
                )
            if res is None:
                logger.debug("finalize: both edits of the streamed bubble failed — resending")
                return False

            if HAS_SESSIONS and original_text:
                try:
                    get_session_manager().record_bot_reply(
                        chat_id, int(placeholder_id), original_text, response
                    )
                except Exception:  # noqa: BLE001
                    pass  # best-effort; failure is non-critical

            # Voice reply is additive — the user already has the text bubble.
            await self._maybe_send_voice(chat_id, user_id, is_group, spoken)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("finalize streamed message failed: %r", exc)
            return False

    async def _stream_reply(
        self,
        chat_id: int,
        user_id: int,
        llm_message: str,
        metadata: dict,
        *,
        original_text: str,
        is_group: bool,
        extra_krow: list | None = None,
        is_deep: bool = False,
    ) -> str:
        """Stream an LLM reply into one Telegram bubble and finalize it.

        Shared by TALK and REASON. Sends nothing up front — the first streamed
        token CREATES the message, later tokens edit it (debounced ~1/700ms),
        and the final formatted reply (explore-question buttons + ``extra_krow``)
        replaces it via ``_finalize_streamed_message``. The native "typing"
        indicator covers the wait; no dots, no ticker. Falls back to a single
        ``_send_response`` for groups, when streaming is disabled, or for
        multi-part / oversized replies (both paths build explore buttons).

        ``llm_message`` is sent to the model (REASON enriches it + appends the
        explore suffix); ``original_text`` is the user's raw text used for
        keyboard context, reaction lookups, and logs. Returns the response
        text ("" if none).
        """
        try:
            from navig.core import Config as _Config
            from navig.core.coerce import coerce_bool as _coerce_bool

            # `navig config set` stores values as RAW STRINGS, so bool("false")
            # is True — the documented off-switch could never turn streaming off.
            # coerce_bool is the canonical config-safe coercion.
            stream_cfg = _coerce_bool(
                _Config().get("telegram.stream_replies", True), default=True
            )
        except Exception:  # noqa: BLE001
            stream_cfg = True  # fail open: streaming is the better UX

        _stream_state = {
            "placeholder_id": None,
            "last_edit_at": 0.0,
            "last_sent_text": "",
            "streaming_started": False,
            # Time-to-first-token is the latency the user actually feels; total
            # latency alone hides whether a long reply started promptly.
            "started_at": time.monotonic(),
        }

        async def _stream_on_partial(accumulated: str) -> None:
            # First token SENDS the message; later tokens edit it in place,
            # debounced (~1 edit/700ms; Telegram caps editMessageText ~1/s).
            # The first token bypasses the debounce so the reply starts the
            # instant the model emits text.
            if not accumulated:
                return
            _first_token = not _stream_state["streaming_started"]
            _stream_state["streaming_started"] = True
            now = time.monotonic()
            if _first_token:
                logger.info(
                    "telegram reply first token after %dms (deep=%s)",
                    int((now - _stream_state["started_at"]) * 1000),
                    is_deep,
                )
            if not _first_token and (now - _stream_state["last_edit_at"]) < 0.45:
                return
            # Never stream the EXPLORE_Q marker (or a half-typed one) into the live
            # bubble: it is a rendering instruction, and if the final edit fails the
            # partial is what the user is left looking at.
            visible = accumulated
            if HAS_KEYBOARDS:
                try:
                    from navig.gateway.channels.telegram_keyboards import (
                        hide_explore_partial,
                    )

                    visible = hide_explore_partial(accumulated)
                except Exception:  # noqa: BLE001
                    visible = accumulated
            if not visible.strip():
                return
            text_to_send = visible[-3800:]  # safe under Telegram's 4096 cap
            pid = _stream_state["placeholder_id"]
            if pid is None:
                try:
                    _m = await self.send_message(
                        chat_id, text_to_send + "…", parse_mode=None
                    )
                    _stream_state["placeholder_id"] = (_m or {}).get("message_id")
                    _stream_state["last_edit_at"] = now
                    _stream_state["last_sent_text"] = text_to_send
                except Exception as exc:  # noqa: BLE001
                    logger.debug("stream first-send failed: %r", exc)
                return
            if text_to_send == _stream_state["last_sent_text"]:
                return
            _stream_state["last_edit_at"] = now
            _stream_state["last_sent_text"] = text_to_send
            try:
                await self.edit_message(chat_id, pid, text_to_send + "…", parse_mode=None)
            except Exception as exc:  # noqa: BLE001
                logger.debug("stream edit_message skipped: %r", exc)

        on_partial_cb = _stream_on_partial if (stream_cfg and not is_group) else None

        # Live progress + debug X-ray. The deep path runs tools before answering
        # (and doesn't stream tokens), so a minimal "searching…/reading…" line
        # keeps the wait legible and then becomes the answer bubble. Debug mode
        # collects the full X-ray to append under the answer — on every message,
        # deep or not. Groups stay quiet. The renderer subscribes via the status
        # sink channel_router fans StatusEvents into.
        _is_debug = self._is_debug_mode(user_id) and not is_group
        _want_progress = is_deep and not is_group
        progress = None
        if HAS_PROGRESS and (_want_progress or _is_debug):
            try:
                progress = TelegramProgressRenderer(
                    self,
                    chat_id,
                    own_bubble=_want_progress,
                    debug=_is_debug,
                    send_info=metadata.get("_debug_send_info"),
                )
                metadata = {**metadata, "_status_sink": progress.on_event}
            except Exception as exc:  # noqa: BLE001
                logger.debug("progress renderer init skipped: %r", exc)
                progress = None

        typing_task = asyncio.create_task(self._keep_typing(chat_id))
        try:
            response = await self.on_message(
                channel="telegram",
                user_id=str(user_id),
                message=llm_message,
                metadata=metadata,
                on_partial=on_partial_cb,
            )
        finally:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass  # cancelled once the reply lands

        _ph_id = _stream_state["placeholder_id"]
        # Reuse the progress bubble as the answer bubble so the user watches one
        # message become the reply, instead of a status message + a fresh answer.
        if _ph_id is None and progress is not None and progress.message_id is not None:
            _ph_id = progress.message_id
        if response:
            # Debug mode appends the X-ray (Markdown) UNDER the answer so both are
            # rendered by the same md_to_html pass. Raw HTML would be escaped there.
            if progress is not None and _is_debug:
                try:
                    response = response + progress.build_debug_block_md()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("debug block append skipped: %r", exc)
            _finalized = False
            if _ph_id is not None:
                _finalized = await self._finalize_streamed_message(
                    chat_id,
                    _ph_id,
                    response,
                    original_text=original_text,
                    user_id=user_id,
                    is_group=is_group,
                    extra_krow=extra_krow,
                    is_deep=is_deep,
                )
            if not _finalized:
                if _ph_id is not None:
                    try:
                        await self.delete_message(chat_id, _ph_id)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("stream placeholder delete failed: %r", exc)
                await self._send_response(
                    chat_id,
                    response,
                    original_text,
                    user_id=user_id,
                    is_group=is_group,
                    extra_krow=extra_krow,
                    is_deep=is_deep,
                )
        elif _ph_id is not None:
            try:
                await self.delete_message(chat_id, _ph_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("stream placeholder delete failed: %r", exc)

        # The progress bubble ("💭 Thinking…") is only the answer bubble when
        # streaming never created its own placeholder above (line ~3198). When
        # it DID, this one is an orphan: never reused, never edited, never
        # deleted — the "Thinking…" stuck forever over every deep reply
        # (measured 2026-10). Delete it here, in BOTH branches (answered or not).
        _orphan = _orphan_progress_id(progress, _ph_id)
        if _orphan is not None:
            try:
                await self.delete_message(chat_id, _orphan)
            except Exception as exc:  # noqa: BLE001
                logger.debug("orphan progress bubble delete failed: %r", exc)

        return response or ""

    async def _handle_talk(
        self,
        text: str,
        chat_id: int,
        user_id: int,
        metadata: dict,
        session,
        session_manager,
        is_group: bool,
        entity_signal: bool = False,
    ) -> None:
        """TALK mode — direct reply, no decorations, ≤3 lines, ≤2s."""
        turn_t0 = time.monotonic()

        # TALK mode should stay low-latency by default. If caller didn't set an
        # explicit tier override, steer to the small tier and mark the request
        # latency-sensitive so the UnifiedRouter can prefer faster providers.
        if not metadata.get("tier_override"):
            metadata["tier_override"] = "small"
        metadata.setdefault("latency_sensitive", True)

        # Universal safety net: even short messages that slipped past the
        # classifier may reference a named entity.  Inject an honesty hint
        # so the LLM never invents details it cannot verify.
        if HAS_CLASSIFIER and entity_signal:
            metadata = {
                **metadata,
                "llm_hint": (
                    "If the user's message references a title, person, event, "
                    "or named entity that you cannot verify with certainty "
                    "from your training data, say so honestly rather than "
                    "inventing details."
                ),
            }
        debug_krow = (
            [{"text": _tr("tg.main.btn_debug"), "callback_data": "dbg_trace"}]
            if self._is_debug_mode(user_id)
            else None
        )
        # Photo context (OCR + description) goes to the LLM only — `text`
        # stays the clean caption for original_text, limits and recording.
        _photo_ctx = str(metadata.get("photo_context") or "")
        _llm_message = f"{_photo_ctx}\n\n{text}" if _photo_ctx else text
        _mark_raw_user_message(metadata, text)
        llm_t0 = time.monotonic()
        response = await self._stream_reply(
            chat_id,
            user_id,
            _llm_message,
            metadata,
            original_text=text,
            is_group=is_group,
            extra_krow=debug_krow,
        )
        llm_ms = int((time.monotonic() - llm_t0) * 1000)

        if response:
            self._persist_updated_language(metadata, chat_id, user_id, session_manager, is_group)
            self._record_assistant_msg(
                session, session_manager, chat_id, user_id, response, is_group
            )
            total_ms = int((time.monotonic() - turn_t0) * 1000)
            if total_ms >= _TALK_SLOW_LOG_MS:
                logger.warning(
                    "Telegram TALK slow: chat_id=%s user_id=%s llm_ms=%s total_ms=%s text_chars=%d",
                    chat_id,
                    user_id,
                    llm_ms,
                    total_ms,
                    len(text),
                )

            await self._maybe_auto_continue(
                chat_id=chat_id,
                user_id=user_id,
                metadata=metadata,
                trigger_text=response,
                session=session,
                session_manager=session_manager,
                is_group=is_group,
            )

    async def _maybe_auto_continue(
        self,
        chat_id: int,
        user_id: int,
        metadata: dict,
        trigger_text: str,
        session,
        session_manager,
        is_group: bool,
    ) -> None:
        """Run a single conservative continuation turn when policy allows."""
        try:
            from navig.core.continuation import (
                apply_busy_suppression,
                classify_continuation_state,
                consume_skip,
                get_busy_suppression,
                mark_continued,
                merge_policy,
                policy_from_context,
                should_auto_continue,
            )
            from navig.spaces.next_action import build_continuation_prompt
            from navig.store.runtime import get_runtime_store

            store = get_runtime_store()
            state = store.get_ai_state(user_id)
            if not state or state.get("mode") != "active":
                return

            context = state.get("context") or {}
            policy = policy_from_context(context)
            classifier_state, classifier_reason = classify_continuation_state(trigger_text)
            from navig.agent import judges

            judges.continuation_state(trigger_text, classifier_state)  # shadow-only, background
            context = {
                **context,
                "continuation": {
                    **(context.get("continuation") or {}),
                    "last_classifier_state": classifier_state,
                    "last_classifier_reason": classifier_reason,
                },
            }
            context = apply_busy_suppression(
                context,
                classifier_state,
                classifier_reason,
                profile=policy.profile,
            )
            busy_active, busy_reason, busy_until = get_busy_suppression(context)
            if busy_active:
                context = {
                    **context,
                    "continuation": {
                        **(context.get("continuation") or {}),
                        "last_skip_reason": f"busy_suppressed:{busy_reason}",
                        "busy_until": busy_until,
                    },
                }
            should_run, reason = should_auto_continue(trigger_text, policy, context)

            if reason == "skip_next":
                context = consume_skip(context)
                store.set_ai_state(
                    user_id=user_id,
                    chat_id=chat_id,
                    mode="active",
                    persona=state.get("persona"),  # None keeps the stored persona
                    context=context,
                )
                return

            if not should_run:
                context = {
                    **context,
                    "continuation": {
                        **(context.get("continuation") or {}),
                        "last_skip_reason": reason,
                    },
                }
                store.set_ai_state(
                    user_id=user_id,
                    chat_id=chat_id,
                    mode="active",
                    persona=state.get("persona"),  # None keeps the stored persona
                    context=context,
                )
                return

            if policy.dry_run:
                store.set_ai_state(
                    user_id=user_id,
                    chat_id=chat_id,
                    mode="active",
                    persona=state.get("persona"),  # None keeps the stored persona
                    context=context,
                )
                await self.send_message(
                    chat_id,
                    "[dry-run] continuation would run here.",
                    parse_mode=None,
                )
                return

            preferred_space = (context.get("continuation") or {}).get("space", "")
            followup_prompt = build_continuation_prompt(preferred_space=preferred_space)

            typing_task = asyncio.create_task(self._keep_typing(chat_id))
            try:
                next_response = await self.on_message(
                    channel="telegram",
                    user_id=str(user_id),
                    message=followup_prompt,
                    metadata={**metadata, "auto_continuation_turn": True},
                )
            finally:
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError:
                    pass  # expected during task cancellation
            if not next_response:
                return

            self._persist_updated_language(metadata, chat_id, user_id, session_manager, is_group)
            self._record_assistant_msg(
                session,
                session_manager,
                chat_id,
                user_id,
                next_response,
                is_group,
            )
            await self._send_response(
                chat_id,
                f"\u21AA\ufe0f {next_response}",
                followup_prompt,
                user_id=user_id,
                is_group=is_group,
            )

            updated_context = mark_continued(context)
            updated_context = merge_policy(updated_context, skip_next=False)
            store.set_ai_state(
                user_id=user_id,
                chat_id=chat_id,
                mode="active",
                persona=state.get("persona"),  # None keeps the stored persona
                context=updated_context,
            )
        except Exception as exc:
            logger.debug("Auto continuation skipped due to error: %s", exc)

    async def _handle_reason(
        self,
        text: str,
        chat_id: int,
        user_id: int,
        metadata: dict,
        session,
        session_manager,
        is_group: bool,
        entity_signal: bool = False,
    ) -> None:
        """REASON mode — web-grounded answer, streamed live, with explore buttons."""
        # Tier by depth. A real information question ("info about Fight Club")
        # goes to the RESEARCH tier: the desktop-grade brain (Claude Opus when a
        # key is present), native web/wiki/browser tools, full token budget and
        # real thinking. This is the fix for the shallow-answer complaint — the
        # old code hard-pinned REASON to "small" (an ~8B model, 1024 tokens, no
        # tools) purely for latency. A borderline/quick REASON message still uses
        # the fast tier. An explicit caller tier (e.g. a /big override) wins.
        metadata = dict(metadata)
        _depth = metadata.get("answer_depth", "deep")  # REASON defaults to deep
        metadata.setdefault("tier_override", "research" if _depth == "deep" else "small")

        # Entity enrichment: silently fetch web context for named title /
        # person references so the model grounds factual questions instead
        # of confabulating.
        _enriched_text = text
        _grounded = False
        _read_urls: list[str] = []
        if HAS_CLASSIFIER and entity_signal:
            try:
                from navig.tools import get_pipeline_registry as _get_pipeline_registry

                _reg = _get_pipeline_registry()
                _sr = await asyncio.wait_for(
                    _reg.run_tool("search", {"query": text}), timeout=3.0
                )
                if _sr.success and isinstance(_sr.output, dict):
                    _hits = _sr.output.get("results") or _sr.output.get("items") or []
                    if _hits:
                        # Attribute the answering engine (owner requirement: every
                        # surface reports which provider actually answered).
                        _via = str(_sr.output.get("provider") or "").strip()
                        _ctx = [f"[Web context — via {_via}]" if _via else "[Web context]"]
                        for _i, _h in enumerate(_hits[:3], 1):
                            _t = _h.get("title", "")
                            _sn = _h.get("snippet", "")
                            _u = _h.get("url", "")
                            _line = (
                                f"{_i}. {_t}"
                                + (f" — {_sn}" if _sn else "")
                                + (f" ({_u})" if _u else "")
                            )
                            _ctx.append(_line)
                        _enriched_text = "\n".join(_ctx) + "\n\nUser message: " + text
                        _grounded = True
                        _read_urls = [str(_h.get("url") or "").strip() for _h in _hits[:3]]
            except Exception:  # noqa: BLE001
                pass  # silent; never surface search errors in REASON mode

            # Search was warranted (entity signal) but returned nothing usable —
            # tell the model to hedge honestly instead of confabulating.
            if not _grounded:
                _enriched_text = _enriched_text + _NO_WEB_GROUNDING_HINT

        _extra_krow: list[dict[str, str]] = (
            [{"text": _tr("tg.main.btn_debug"), "callback_data": "dbg_trace"}]
            if self._is_debug_mode(user_id)
            else []
        )
        # Read-site buttons from the (silent) enrichment search — the same one-tap
        # "read the source" ACT offers, now for factual questions that reference a
        # site. Read buttons lead the row; the debug button (if any) trails.
        if HAS_KEYBOARDS and _read_urls:
            try:
                from navig.gateway.channels.telegram_keyboards import build_read_site_buttons

                # Room for 3 read buttons on their own; 2 when the debug button
                # shares the row (debug mode only).
                _rmax = 2 if _extra_krow else 3
                _rbtns = build_read_site_buttons(_read_urls, max_n=_rmax, query=text)
                if _rbtns:
                    _extra_krow = _rbtns + _extra_krow
                    _enriched_text = (
                        f"{_enriched_text}\n\n[UI note] '🔎 Read …' button(s) are attached "
                        "that open and read the source for the user on tap. Do NOT offer to "
                        "fetch or open a site yourself — tell them to tap one."
                    )
            except Exception:  # noqa: BLE001
                pass  # buttons are best-effort; never block the reply
        # Photo context (OCR + description) prepended AFTER the grounding
        # rebinding and read-buttons note so it survives both — web search
        # still queried the clean caption above.
        if _photo_ctx := str(metadata.get("photo_context") or ""):
            _enriched_text = f"{_photo_ctx}\n\n{_enriched_text}"
        # Deep answers earn rich formatting — tell the model exactly what Telegram
        # renders so it composes a scannable card, not a plain wall of text. Only
        # the research tier gets this; a borderline/quick REASON stays terse.
        _fmt_hint = _TELEGRAM_FORMAT_HINT if _depth == "deep" else ""
        # Stream live like TALK. The EXPLORE_Q line the model appends is
        # turned into explore-question buttons by _finalize_streamed_message.
        _mark_raw_user_message(metadata, text)
        response = await self._stream_reply(
            chat_id,
            user_id,
            _enriched_text + _fmt_hint + _EXPLORE_SUFFIX,
            metadata,
            original_text=text,
            is_group=is_group,
            extra_krow=(_extra_krow or None),
            is_deep=(_depth == "deep"),
        )
        if response:
            self._persist_updated_language(metadata, chat_id, user_id, session_manager, is_group)
            self._record_assistant_msg(
                session, session_manager, chat_id, user_id, response, is_group
            )

    async def _handle_code(
        self,
        text: str,
        chat_id: int,
        user_id: int,
        metadata: dict,
        session,
        session_manager,
        is_group: bool,
    ) -> None:
        """CODE mode — coder tier, fenced code block, model footer."""
        metadata = dict(metadata)
        if "tier_override" not in metadata:
            metadata["tier_override"] = "coder_big"

        intro = await self.send_message(
            chat_id, _tr("tg.main.coder_scaffolding"), parse_mode=None
        )
        intro_id = (intro or {}).get("message_id")

        # Photo context (OCR + description) goes to the LLM only, as in TALK/REASON —
        # a captioned photo ("debug this screenshot") classifies CODE too.
        _llm_message = text
        if _photo_ctx := str(metadata.get("photo_context") or ""):
            _llm_message = f"{_photo_ctx}\n\n{text}"
            _mark_raw_user_message(metadata, text)

        typing_task = asyncio.create_task(self._keep_typing(chat_id))
        try:
            response = await self.on_message(
                channel="telegram",
                user_id=str(user_id),
                message=_llm_message,
                metadata=metadata,
            )
        finally:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        if not response:
            return

        self._persist_updated_language(metadata, chat_id, user_id, session_manager, is_group)

        if self._is_debug_mode(user_id):
            model_name = self._resolve_model_name(metadata)
            suffix = (
                _tr("tg.mainx.done_model", model=model_name)
                if model_name
                else "\n\n" + _tr("tg.fmt.done")
            )
        else:
            suffix = "\n\n" + _tr("tg.fmt.done")
        if HAS_KEYBOARDS:
            # CODE renders no explore buttons — but a model that saw the marker in
            # earlier turns still appends it. Never show the instruction itself.
            try:
                from navig.gateway.channels.telegram_keyboards import strip_explore_marker

                response = strip_explore_marker(response)
            except Exception:  # noqa: BLE001
                pass  # best-effort; never block the reply
        final_text = f"{response}{suffix}"

        self._record_assistant_msg(session, session_manager, chat_id, user_id, response, is_group)

        if intro_id:
            try:
                await self.edit_message(
                    chat_id,
                    intro_id,
                    self._md_to_html(final_text),
                    parse_mode="HTML",
                )
                return
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
        await self._send_response(chat_id, final_text, text, user_id=user_id, is_group=is_group)

    async def _handle_act(
        self,
        text: str,
        chat_id: int,
        user_id: int,
        metadata: dict,
        session,
        session_manager,
        is_group: bool,
    ) -> None:
        """ACT mode — cinematic status pipeline with live tool execution."""

        # Send the initial sentinel message
        sentinel = await self.send_message(
            chat_id,
            _tr("tg.mainx.initializing"),
            parse_mode=None,
        )
        sentinel_id = (sentinel or {}).get("message_id")
        if not sentinel_id:
            # Fallback: no message ID → degrade to REASON mode
            await self._handle_reason(
                text, chat_id, user_id, metadata, session, session_manager, is_group
            )
            return

        renderer = StatusRenderer(self, chat_id, sentinel_id)

        tool_results = []
        tool_names_run: list[str] = []
        tool_errors: list[str] = []

        # ── Step 1: classify which tools to call ──
        try:
            from navig.tools import get_pipeline_registry

            registry = get_pipeline_registry()

            tools_to_call = select_tools_for_text(text)
            url = extract_url(text)

            await renderer.update(
                _tr("tg.mainx.connecting"),
                detail=_tr("tg.mainx.tools_queued", count=len(tools_to_call)),
                progress=1,
                icon="🔗",
            )

            total = len(tools_to_call)
            for idx, tool_name in enumerate(tools_to_call):
                # Build args per tool
                args: dict = {}
                if tool_name in ("site_check", "web_fetch", "browser_fetch"):
                    if url:
                        args["url"] = url
                    else:
                        await renderer.warn(tool_name, _tr("tg.mainx.no_url"))
                        tool_errors.append(tool_name)
                        continue
                elif tool_name == "search":
                    args["query"] = text
                elif tool_name == "code_exec_sandbox":
                    import re as _re

                    code_m = _re.search(r"`{3}[\w]*\n([\s\S]+?)\n`{3}", text) or _re.search(
                        r"`([^`]+)`", text
                    )
                    if code_m:
                        args["code"] = code_m.group(1)
                        args["language"] = "python"
                    else:
                        await renderer.warn(tool_name, _tr("tg.mainx.no_code"))
                        tool_errors.append(tool_name)
                        continue

                progress_val = 2 + round((idx + 1) / total * 6)

                async def _status(step, detail="", progress=0, _tn=tool_name):
                    await renderer.update(step, detail=detail, progress=progress, icon="🔔")

                result = await registry.run_tool(tool_name, args, on_status=_status)
                tool_names_run.append(tool_name)

                if result.success:
                    tool_results.append(result)
                    await renderer.update(
                        _tr("tg.mainx.tool_complete", tool=tool_name),
                        detail=self._summarize_tool_result(result),
                        progress=progress_val,
                        icon="✅",
                    )
                else:
                    await renderer.warn(tool_name, result.error or _tr("tg.mainx.unknown_error"))
                    tool_errors.append(tool_name)

        except Exception as tool_exc:
            logger.exception("Tool pipeline error: %s", tool_exc)
            await renderer.warn("tool_pipeline", str(tool_exc))

        # ── Step 2: call LLM with tool context ──
        await renderer.update(_tr("tg.mainx.analyzing"), progress=8, icon="🧠")

        tool_context = self._build_act_tool_context(tool_results)

        augmented_message = text
        if tool_context:
            augmented_message = (
                f"{text}\n\n"
                "[Website analysis instructions]\n"
                "Use the tool outputs to provide concrete website intelligence, not generic uptime text.\n"
                "Return concise bullets with these headings in this order:\n"
                "- Website\n"
                "- What it does\n"
                "- Key sections and features\n"
                "- Technical signals (status, latency, TLS, rendering clues)\n"
                "- Notable issues or unknowns\n"
                "If a field is missing, explicitly say 'Not detected'.\n\n"
                f"[Tool results]\n{tool_context.strip()}"
            )

        # Honest-hedge: a web search was attempted but yielded nothing usable
        # (skipped / rate-limited / empty) → tell the model to admit the gap
        # instead of confabulating an answer from thin training-data memory.
        if "search" in tool_names_run:
            _search_grounded = any(
                r.name == "search" and isinstance(r.output, dict) and r.output.get("results")
                for r in tool_results
            )
            if not _search_grounded:
                augmented_message = f"{augmented_message}{_NO_WEB_GROUNDING_HINT}"

        # Read-site buttons: when the search surfaced result URLs, attach a row of
        # "🔎 <site>" buttons (top few, deduped by domain) that web_fetch on tap —
        # and tell the model NOT to offer to open/fetch a site itself. A "yes, dig in"
        # reply routes to the tool-less conversational tier, which is exactly what
        # answered "can't access web directly"; the buttons ARE that capability.
        _read_krow: list[dict[str, str]] | None = None
        if HAS_KEYBOARDS:
            _urls: list[str] = []
            for r in tool_results:
                if r.name == "search" and isinstance(r.output, dict):
                    _urls = [
                        str(h.get("url") or "").strip()
                        for h in (r.output.get("results") or [])
                    ]
                    break
            if any(_urls):
                try:
                    from navig.gateway.channels.telegram_keyboards import (
                        build_read_site_buttons,
                    )

                    _btns = build_read_site_buttons(_urls, max_n=3, query=text)
                    if _btns:
                        _read_krow = _btns
                        augmented_message = (
                            f"{augmented_message}\n\n[UI note] '🔎 Read …' button(s) are "
                            "attached that open and read the top result(s) for the user on "
                            "tap. Do NOT offer to fetch, open, browse, or 'dig into' a site "
                            "yourself — if more detail would help, tell them to tap one."
                        )
                except Exception:  # noqa: BLE001
                    pass  # buttons are best-effort; never block the reply

        # Photo context (OCR + description) for the LLM only — the tools above
        # still ran on the clean caption ("scan this invoice" must see the OCR).
        if _photo_ctx := str(metadata.get("photo_context") or ""):
            augmented_message = f"{_photo_ctx}\n\n{augmented_message}"
            _mark_raw_user_message(metadata, text)

        typing_task = asyncio.create_task(self._keep_typing(chat_id))
        try:
            llm_response = await self.on_message(
                channel="telegram",
                user_id=str(user_id),
                message=augmented_message,
                metadata=metadata,
            )
        except Exception as llm_exc:
            llm_response = f"LLM call failed: {llm_exc}"
        finally:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError:
                pass  # task cancelled; expected during shutdown

        # ── Step 3: finalize ──
        self._persist_updated_language(metadata, chat_id, user_id, session_manager, is_group)
        model_name = self._resolve_model_name(metadata)

        # Build structured conclusion
        conclusion: dict = {}
        for r in tool_results:
            if r.name == "site_check" and isinstance(r.output, dict):
                out = r.output
                conclusion["Status"] = (
                    f"HTTP {out.get('status_code')} · {'online' if out.get('online') else 'offline'}"
                )
                conclusion["Latency"] = f"{out.get('latency_ms')}ms"
                if out.get("cert_expiry"):
                    conclusion["TLS cert"] = out["cert_expiry"]
            elif r.name == "search" and isinstance(r.output, dict):
                results = r.output.get("results", [])
                if results:
                    conclusion["Top result"] = results[0].get("title", "")[:60]
                    conclusion["URL"] = results[0].get("url", "")[:60]

        # Analysis is sent as a formatted follow-up message after the card (see Step 4)

        if tool_errors:
            conclusion["Skipped"] = ", ".join(tool_errors)

        await renderer.finalize(
            conclusion=conclusion,
            title="RESULT",
            n_tools=len(tool_names_run),
            model_name=model_name,
        )

        # ── Step 4: Visual Artifacts ──
        for r in tool_results:
            if isinstance(r.output, dict) and "_screenshot" in r.output:
                caption_text = r.output.get("url", r.name)
                try:
                    await self.send_photo(
                        chat_id=chat_id,
                        photo_data=r.output["_screenshot"],
                        caption=f"📸 {caption_text}",
                    )
                except Exception as _ep:
                    logger.warning("Failed to send screenshot artifact: %s", _ep)

        if llm_response:
            # Route through _send_response so an EXPLORE_Q: line the model appends
            # is stripped into inline explore BUTTONS (not shown as raw text) and the
            # same formatting / action-card / voice pipeline as REASON and TALK
            # applies. The old direct send_message bypassed all of that — which is
            # why ACT-mode replies leaked "EXPLORE_Q: …" as literal text.
            await self._send_response(
                chat_id,
                llm_response,
                text,
                user_id=user_id,
                is_group=is_group,
                extra_krow=_read_krow,
            )
            self._record_assistant_msg(
                session, session_manager, chat_id, user_id, llm_response, is_group
            )

    def _summarize_tool_result(self, result) -> str:
        """Compact, tool-specific summary for ACT step progress lines."""
        if not result.success:
            return f"⚠️ {result.error or _tr('tg.mainx.unknown_error')}"

        output = result.output
        if isinstance(output, dict):
            if result.name == "site_check":
                status = output.get("status_code")
                latency = output.get("latency_ms")
                redirects = output.get("redirects")
                url = str(output.get("final_url") or output.get("url") or "")
                parts = [
                    f"url: {url[:48]}" if url else "",
                    f"status: {status}" if status is not None else "",
                    f"latency: {latency}ms" if latency is not None else "",
                    f"redirects: {redirects}" if redirects is not None else "",
                ]
                return " · ".join(p for p in parts if p)[:120]

            if result.name in {"browser_fetch", "web_fetch"}:
                url = str(output.get("url") or "")
                method = output.get("method")
                chars = output.get("chars")
                status = output.get("status_code")
                parts = [
                    f"url: {url[:48]}" if url else "",
                    f"method: {method}" if method else "",
                    f"status: {status}" if status is not None else "",
                    f"chars: {chars}" if chars is not None else "",
                ]
                return " · ".join(p for p in parts if p)[:120]

            if result.name == "search":
                results = output.get("results") if isinstance(output.get("results"), list) else []
                top = ""
                if results and isinstance(results[0], dict):
                    top = str(results[0].get("title") or "")
                summary = f"results: {len(results)}"
                if top:
                    summary += f" · top: {top[:56]}"
                return summary[:120]

        return result.summary()[:120]

    def _build_act_tool_context(self, tool_results: list) -> str:
        """Build focused ACT context for LLM synthesis without noisy raw blobs."""
        lines: list[str] = []
        for result in tool_results:
            output = result.output
            if not isinstance(output, dict):
                lines.append(f"{result.name}.output={str(output)[:200]}")
                continue

            if result.name == "site_check":
                keys = [
                    "url",
                    "final_url",
                    "status_code",
                    "online",
                    "latency_ms",
                    "redirects",
                    "cert_expiry",
                ]
                for key in keys:
                    value = output.get(key)
                    if value not in (None, ""):
                        lines.append(f"site_check.{key}={value}")
                continue

            if result.name in {"browser_fetch", "web_fetch"}:
                keys = ["url", "method", "status_code", "elapsed_ms", "chars", "cached"]
                for key in keys:
                    value = output.get(key)
                    if value not in (None, ""):
                        lines.append(f"{result.name}.{key}={value}")

                content = str(output.get("content") or "").strip()
                if content:
                    compact = re.sub(r"\s+", " ", content)
                    snippet = self._trim_preview(compact, max_chars=900)
                    lines.append(f"{result.name}.content_snippet={snippet}")
                continue

            if result.name == "search":
                results = output.get("results") if isinstance(output.get("results"), list) else []
                lines.append(f"search.count={len(results)}")
                for index, item in enumerate(results[:3], start=1):
                    if not isinstance(item, dict):
                        continue
                    title = self._trim_preview(str(item.get("title") or ""), max_chars=120)
                    url = self._trim_preview(str(item.get("url") or ""), max_chars=180)
                    snippet = self._trim_preview(str(item.get("snippet") or ""), max_chars=220)
                    if title:
                        lines.append(f"search.{index}.title={title}")
                    if url:
                        lines.append(f"search.{index}.url={url}")
                    if snippet:
                        lines.append(f"search.{index}.snippet={snippet}")
                continue

            for key, value in output.items():
                if str(key).startswith("_") or value in (None, ""):
                    continue
                lines.append(f"{result.name}.{key}={self._trim_preview(str(value), max_chars=220)}")

        return "\n".join(lines)

    @staticmethod
    def _trim_preview(text: str, max_chars: int = 520) -> str:
        """Trim text on word boundary and add ellipsis when needed."""
        cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
        if len(cleaned) <= max_chars:
            return cleaned

        trimmed = cleaned[:max_chars].rstrip()
        split_at = trimmed.rfind(" ")
        if split_at >= int(max_chars * 0.6):
            trimmed = trimmed[:split_at].rstrip()
        return f"{trimmed}…"

    @staticmethod
    def _md_to_html(text: str) -> str:
        """Convert LLM markdown to Telegram HTML (parse_mode='HTML').

        Delegates to the canonical, full-featured converter
        :func:`navig.gateway.channels.telegram_html.md_to_html` so the main reply
        renders the same rich set as every other surface \u2014 fenced code blocks,
        links, blockquotes (incl. expandable), strikethrough, spoilers \u2014 not just
        the bold/italic/heading/bullet subset this used to handle. Never raises:
        on any failure it degrades to HTML-escaped text so the reply still sends.
        """
        try:
            from navig.gateway.channels.telegram_html import md_to_html

            return md_to_html(text)
        except Exception:  # noqa: BLE001 \u2014 the reply path must never break on formatting
            import html as _html

            return _html.escape(str(text or ""), quote=False)

    # ── Shared helpers ──────────────────────────────────────────────────────

    def _record_assistant_msg(
        self,
        session,
        session_manager,
        chat_id: int,
        user_id: int,
        text: str,
        is_group: bool,
    ) -> None:
        """Record assistant reply in session history (best-effort).

        The EXPLORE_Q marker is stripped first: it is a rendering instruction, and a
        history full of raw "EXPLORE_Q: …" lines teaches the model to write it on turns
        that never asked for it.
        """
        if HAS_SESSIONS and session and session_manager:
            try:
                from navig.gateway.channels.telegram_keyboards import strip_explore_marker

                text = strip_explore_marker(text or "")
                session_manager.add_assistant_message(
                    chat_id=chat_id,
                    user_id=user_id,
                    text=text,
                    is_group=is_group,
                )
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

    async def _handle_photo_vision(
        self,
        chat_id: int,
        user_id: int,
        is_group: bool,
        message: dict,
    ) -> PhotoVisionResult | None:
        """Handle a photo message by routing it through the vision model.

        Resolves the best vision provider/model from session overrides → config
        → active provider → any connected provider. Downloads the largest photo
        variant from Telegram, sends it to the resolved vision model, and posts
        the description back.

        Returns the OCR text and description for the CALLER to hand to the agent
        (captioned-photo path), or None on any failure. Bare ``return`` on the
        failure paths is the None of this union.
        """
        import base64

        caption = message.get("caption", "") or ""

        # Resolve vision model
        session_overrides: dict = {}
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session_overrides = sm.get_all_session_overrides(chat_id, user_id, is_group=is_group)
        except Exception:  # noqa: BLE001
            pass

        try:
            from navig.providers.discovery import get_vision_api_format, resolve_vision_model

            vision = resolve_vision_model(session_overrides)
        except Exception:  # noqa: BLE001
            vision = None

        if not vision:
            await self.send_message(
                chat_id,
                _tr("tg.main.no_vision"),
                parse_mode="HTML",
            )
            return

        provider_id, model_name, reason = vision
        api_format = get_vision_api_format(provider_id)

        # Get the largest photo variant
        photos = message.get("photo", [])
        if not photos:
            await self.send_message(chat_id, _tr("tg.main.photo_unreadable"), parse_mode=None)
            return
        best_photo = max(photos, key=lambda p: p.get("file_size", 0))
        file_id = best_photo.get("file_id")
        if not file_id:
            await self.send_message(chat_id, _tr("tg.main.photo_unreadable"), parse_mode=None)
            return

        # Signal we're processing
        try:
            await self._api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        except Exception:  # noqa: BLE001
            pass

        # Download file from Telegram
        try:
            file_info = await self._api_call("getFile", {"file_id": file_id})
            if not file_info:
                await self.send_message(
                    chat_id, _tr("tg.main.photo_no_fetch"), parse_mode=None
                )
                return
            file_path = file_info.get("file_path", "")
            if not file_path:
                await self.send_message(
                    chat_id, _tr("tg.main.photo_no_fetch"), parse_mode=None
                )
                return

            dl_url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
            if not self._session:
                await self.send_message(
                    chat_id, _tr("tg.main.no_http_session"), parse_mode=None
                )
                return

            async with self._session.get(dl_url) as dl_resp:
                if dl_resp.status != 200:
                    await self.send_message(chat_id, _tr("tg.main.photo_download_failed"), parse_mode=None)
                    return
                image_bytes = await dl_resp.read()
        except Exception as exc:
            logger.warning("Photo download failed for chat %s: %s", chat_id, exc)
            await self.send_message(chat_id, _tr("tg.main.photo_download_failed"), parse_mode=None)
            return

        ocr_text = self._extract_photo_ocr_text(image_bytes)

        # Build the vision API call based on provider format
        b64_image = base64.b64encode(image_bytes).decode()
        prompt = caption or (
            "Describe this image concisely (2-4 sentences). "
            "Focus on what's depicted, key subjects, setting, "
            "and any notable details. Be factual."
        )

        description = await self._call_vision_api(
            provider_id, model_name, api_format, b64_image, prompt
        )

        reply = self._compose_photo_analysis_reply(model_name, description, ocr_text)
        # Tagged `system`: the OCR bubble (and the failure notice) is a
        # machine-generated extract, not conversation — swept the next morning
        # when telegram.system_cleanup is on. The photo itself is the
        # operator's own message and is never touched; the agent's history
        # keeps the full OCR regardless (photo_context is persisted per turn).
        from navig.telegram import chat_tidy

        with chat_tidy.routine("system"):
            if reply:
                await self.send_message(chat_id, reply, parse_mode="HTML")
            else:
                await self.send_message(
                    chat_id,
                    _tr("tg.main.vision_failed"),
                    parse_mode=None,
                )

        # Hand both parts back even when only one is non-None (the incident's
        # shape was OCR-only) — the caller composes what it has for the agent.
        return PhotoVisionResult(ocr_text, description)

    def _extract_photo_ocr_text(self, image_bytes: bytes) -> str | None:
        """Best-effort OCR text extraction for Telegram photos."""
        try:
            from navig.core.ocr import extract_ocr_text_from_image_bytes

            return extract_ocr_text_from_image_bytes(image_bytes)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Photo OCR extraction failed: %s", exc)
            return None

    def _compose_photo_analysis_reply(
        self,
        model_name: str,
        description: str | None,
        ocr_text: str | None,
    ) -> str:
        """Build a safe HTML reply combining vision summary and OCR snippet."""
        parts: list[str] = []
        if description:
            parts.append(html.escape(description.strip()))

        if ocr_text:
            snippet = ocr_text.strip()
            if len(snippet) > 700:
                snippet = snippet[:700] + "…"
            parts.append(f"\n📝 <b>OCR</b>\n<code>{html.escape(snippet)}</code>")

        if not parts:
            return ""

        short_model = model_name.split("/")[-1].split(":")[-1]
        parts.append(f"\n\n<i>👁 {html.escape(short_model)}</i>")
        return "\n".join(parts)

    def _compose_photo_context_block(self, result: PhotoVisionResult | None) -> str:
        """Plain-text (NOT HTML) photo context block for the LLM.

        Two consumers, two formats: the chat bubble keeps its 700-char
        HTML-escaped snippet (``_compose_photo_analysis_reply``); the agent gets
        this fuller raw text because the decisive date can sit far down a
        billing page. Never html-escapes — escaping would feed ``&amp;`` garbage
        to the model. Returns "" when nothing was extracted.
        """
        if not result:
            return ""
        parts: list[str] = []
        if result.ocr_text and result.ocr_text.strip():
            ocr = result.ocr_text.strip()
            if len(ocr) > _PHOTO_OCR_AGENT_CHARS:
                ocr = ocr[:_PHOTO_OCR_AGENT_CHARS] + "…"
            parts.append(f"[Photo attached — OCR]\n{ocr}")
        if result.description and result.description.strip():
            parts.append(f"[Image description]\n{result.description.strip()}")
        return "\n\n".join(parts)

    async def _call_vision_api(
        self,
        provider_id: str,
        model_name: str,
        api_format: str,
        b64_image: str,
        prompt: str,
    ) -> str | None:
        """Call a vision model API and return the text description.

        Supports OpenAI-compatible, Anthropic, and Google formats.
        """

        try:
            import httpx
        except ImportError:
            logger.warning("httpx not available for vision API call")
            return None

        timeout = httpx.Timeout(60.0, connect=10.0)

        try:
            if api_format == "anthropic":
                return await self._call_vision_anthropic(model_name, b64_image, prompt, timeout)
            if api_format == "google":
                return await self._call_vision_google(model_name, b64_image, prompt, timeout)
            # Default: OpenAI-compatible
            return await self._call_vision_openai(
                provider_id, model_name, b64_image, prompt, timeout
            )
        except Exception as exc:
            logger.warning("Vision API call failed (%s/%s): %s", provider_id, model_name, exc)
            return None

    async def _call_vision_openai(
        self,
        provider_id: str,
        model_name: str,
        b64_image: str,
        prompt: str,
        timeout,
    ) -> str | None:
        """OpenAI-compatible vision call (works for groq, xai, nvidia, etc.)."""
        import os as _os

        import httpx

        # Resolve API key and endpoint based on provider
        _PROVIDER_ENDPOINTS: dict[str, tuple[str, list[str]]] = {
            "openai": (
                "https://api.openai.com/v1/chat/completions",
                ["OPENAI_API_KEY"],
            ),
            "groq": (
                "https://api.groq.com/openai/v1/chat/completions",
                ["GROQ_API_KEY"],
            ),
            "xai": (
                "https://api.x.ai/v1/chat/completions",
                ["XAI_API_KEY", "GROK_KEY"],
            ),
            "nvidia": (
                "https://integrate.api.nvidia.com/v1/chat/completions",
                ["NVIDIA_API_KEY", "NIM_API_KEY"],
            ),
            "openrouter": (
                "https://openrouter.ai/api/v1/chat/completions",
                ["OPENROUTER_API_KEY"],
            ),
            "github_models": (
                "https://models.inference.ai.azure.com/chat/completions",
                ["GITHUB_TOKEN"],
            ),
            "mistral": (
                "https://api.mistral.ai/v1/chat/completions",
                ["MISTRAL_API_KEY"],
            ),
            "cerebras": (
                "https://api.cerebras.ai/v1/chat/completions",
                ["CEREBRAS_API_KEY"],
            ),
            "github_copilot": (
                "https://api.githubcopilot.com/chat/completions",
                ["GITHUB_COPILOT_TOKEN"],
            ),
        }

        endpoint, env_keys = _PROVIDER_ENDPOINTS.get(
            provider_id,
            ("https://api.openai.com/v1/chat/completions", ["OPENAI_API_KEY"]),
        )

        api_key = ""
        for k in env_keys:
            api_key = _os.environ.get(k, "")
            if api_key:
                break

        # Fallback to vault
        if not api_key:
            try:
                from navig.providers.registry import get_provider

                manifest = get_provider(provider_id)
                if manifest and manifest.vault_keys:
                    from navig.vault import get_vault, reveal_secret

                    vault = get_vault()
                    for vk in manifest.vault_keys:
                        # reveal_secret unwraps the SecretStr; `get_secret() or ""`
                        # handed a SecretStr into the HTTP payload → auth failed.
                        api_key = reveal_secret(vault, vk)
                        if api_key:
                            break
            except Exception:  # noqa: BLE001
                pass

        if not api_key:
            logger.warning("No API key found for vision provider %s", provider_id)
            return None

        payload = {
            "model": model_name,
            "max_tokens": 500,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{b64_image}",
                                "detail": "auto",
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            r.raise_for_status()
            data = r.json()

        return (
            (data or {}).get("choices", [{}])[0].get("message", {}).get("content", "").strip()
        ) or None

    async def _call_vision_anthropic(
        self,
        model_name: str,
        b64_image: str,
        prompt: str,
        timeout,
    ) -> str | None:
        """Anthropic Claude vision API call."""
        import os as _os

        import httpx

        api_key = _os.environ.get("ANTHROPIC_API_KEY") or _os.environ.get("CLAUDE_API_KEY", "")
        if not api_key:
            try:
                from navig.providers.registry import get_provider as _get_prov
                from navig.vault import get_vault, reveal_secret

                vault = get_vault()
                _manifest = _get_prov("anthropic")
                for _vk in (
                    _manifest.vault_keys
                    if _manifest
                    else ["anthropic/api-key", "anthropic/api_key"]
                ):
                    api_key = reveal_secret(vault, _vk)
                    if api_key:
                        break
            except Exception:  # noqa: BLE001
                pass
        if not api_key:
            return None

        payload = {
            "model": model_name,
            "max_tokens": 500,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": b64_image,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            r.raise_for_status()
            data = r.json()

        blocks = data.get("content", [])
        texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        return " ".join(texts).strip() or None

    async def _call_vision_google(
        self,
        model_name: str,
        b64_image: str,
        prompt: str,
        timeout,
    ) -> str | None:
        """Google Gemini vision API call."""
        import os as _os

        import httpx

        api_key = _os.environ.get("GOOGLE_API_KEY") or _os.environ.get("GEMINI_API_KEY", "")
        if not api_key:
            try:
                from navig.providers.registry import get_provider as _get_prov
                from navig.vault import get_vault, reveal_secret

                vault = get_vault()
                _manifest = _get_prov("google")
                for _vk in (
                    _manifest.vault_keys
                    if _manifest
                    else ["google/api-key", "google/api_key", "gemini/api-key"]
                ):
                    api_key = reveal_secret(vault, _vk)
                    if api_key:
                        break
            except Exception:  # noqa: BLE001
                pass
        if not api_key:
            return None

        endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        )
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "inlineData": {
                                "mimeType": "image/jpeg",
                                "data": b64_image,
                            }
                        },
                        {"text": prompt},
                    ]
                }
            ],
            "generationConfig": {"maxOutputTokens": 500},
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                endpoint,
                params={"key": api_key},
                headers={"Content-Type": "application/json"},
                json=payload,
            )
            r.raise_for_status()
            data = r.json()

        candidates = data.get("candidates", [])
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            texts = [p.get("text", "") for p in parts if "text" in p]
            return " ".join(texts).strip() or None
        return None

    async def _transcribe_voice_message(
        self,
        chat_id: int,
        is_group: bool,
        voice_data: dict | None,
    ) -> tuple[str | None, str]:
        """Download a Telegram voice message, transcribe via STT (Deepgram/Whisper),
        echo the transcript to the chat, and return (transcript, detected_lang).
        Returns (None, "") on failure — a friendly error has already been sent.
        """
        import os as _os
        import tempfile
        from pathlib import Path

        if not _voice_extension_on():
            # Voice notes switched off: nothing is downloaded or sent to an STT
            # provider. Say so in a DM; a group stays quiet.
            if not is_group:
                await self.send_message(
                    chat_id, _tr("tg.main.voice_off_dm"), parse_mode=None
                )
            return None, ""

        file_id = voice_data.get("file_id") if voice_data else None
        if not file_id:
            await self.send_message(chat_id, _tr("tg.main.voice_unreadable"), parse_mode=None)
            return None, ""

        # ── Resolve which STT provider to use based on available keys ────────
        # Priority: Deepgram (fastest) → Whisper API → local Whisper (offline)
        stt_provider = None
        fallback_providers: list = []

        dg_key = _os.environ.get("DEEPGRAM_KEY") or _os.environ.get("DEEPGRAM_API_KEY")
        if not dg_key:
            try:
                from navig.vault import get_vault as _gv2

                # Keys live under the PROVIDER (get_api_key), not a 'deepgram/api-key' label.
                dg_key = _gv2().get_api_key("deepgram") or None
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
        if dg_key:
            stt_provider = _STTProvider.DEEPGRAM

        oai_key = _os.environ.get("OPENAI_API_KEY")
        if not oai_key:
            try:
                from navig.vault import get_vault as _gv2

                oai_key = _gv2().get_api_key("openai") or None
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical
        if oai_key:
            if stt_provider is None:
                stt_provider = _STTProvider.WHISPER_API
            else:
                fallback_providers.append(_STTProvider.WHISPER_API)

        # Local Whisper — works offline, no API key required
        try:
            from navig.voice.stt import whisper_local_available as _wla

            _has_local_whisper = _wla()
        except Exception:
            _has_local_whisper = False
        if _has_local_whisper:
            if stt_provider is None:
                stt_provider = _STTProvider.WHISPER_LOCAL
            else:
                fallback_providers.append(_STTProvider.WHISPER_LOCAL)

        if stt_provider is None:
            await self.send_message(
                chat_id,
                _tr("tg.main.voice_not_configured"),
                parse_mode="HTML",
            )
            return None, ""

        tmp_path: str | None = None
        _recording_task: asyncio.Task | None = None
        try:
            # Signal immediately that we're processing audio — closest Bot API
            # equivalent to a read receipt for voice messages.
            await self._api_call("sendChatAction", {"chat_id": chat_id, "action": "record_voice"})
            _recording_task = asyncio.create_task(self._keep_recording(chat_id))

            # Ask Telegram for the file path
            file_info = await self._api_call("getFile", {"file_id": file_id})
            if not file_info:
                await self.send_message(
                    chat_id, _tr("tg.main.voice_no_file"), parse_mode=None
                )
                return None, ""
            file_path = file_info.get("file_path", "")
            if not file_path:
                await self.send_message(
                    chat_id, _tr("tg.main.voice_no_file"), parse_mode=None
                )
                return None, ""

            # Download the OGG/OPUS file
            dl_url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
            if not self._session:
                await self.send_message(
                    chat_id, _tr("tg.main.voice_no_http_session"), parse_mode=None
                )
                return None, ""

            async with self._session.get(dl_url) as dl_resp:
                if dl_resp.status != 200:
                    await self.send_message(
                        chat_id, _tr("tg.main.voice_download_failed"), parse_mode=None
                    )
                    return None, ""
                audio_bytes = await dl_resp.read()

            with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
                tmp_path = tmp.name
                tmp.write(audio_bytes)

            # Transcribe with detected provider (+ any fallbacks).
            # detect_language=True tells every provider to auto-detect the
            # spoken language rather than forcing "en", so Russian/Chinese/etc.
            # audio is transcribed as-is (not translated to English).
            stt_cfg = _STTConfig(
                provider=stt_provider,
                fallback_providers=fallback_providers,
                detect_language=True,
            )
            result = await _STT(stt_cfg).transcribe(Path(tmp_path))

            if not result.success or not result.text:
                # Map internal error strings to clean, user-friendly messages
                raw_err = result.error or ""
                if "whisper not installed" in raw_err or "No module named 'whisper'" in raw_err:
                    user_msg = (
                        _tr("tg.main.stt_no_whisper")
                    )
                elif "API key" in raw_err or "not set" in raw_err or "not configured" in raw_err:
                    user_msg = _tr("tg.main.stt_no_key")
                elif "timeout" in raw_err.lower():
                    user_msg = _tr("tg.main.stt_timeout")
                elif "too large" in raw_err:
                    user_msg = _tr("tg.main.stt_too_large", detail=raw_err.split(":", 1)[-1].strip())
                else:
                    user_msg = _tr("tg.main.stt_failed")
                await self.send_message(chat_id, user_msg, parse_mode=None)
                return None, ""

            transcript = result.text.strip()

            # Echo transcription — add action cards when debug trace is on
            # This also doubles as a read-receipt so the voice dot clears visually
            heard_kb = None
            _user_from_voice = getattr(voice_data, "from_user_id", None)
            # Debug is PER-USER. Prefer the actual sender; only when we genuinely
            # can't identify them do we fall back to "any allowed user" — the old
            # unconditional fallback meant one user enabling debug turned the voice
            # echo on for everyone.
            if _user_from_voice is not None:
                _debug_active = self._is_debug_mode(_user_from_voice)
            else:
                _debug_active = any(
                    uid in getattr(self, "_debug_users", set()) for uid in self.allowed_users
                )
            if _debug_active:
                heard_kb = [
                    [
                        {"text": _tr("tg.main.btn_process"), "callback_data": "heard_process"},
                        {"text": _tr("tg.main.btn_retranscribe"), "callback_data": "heard_retry"},
                        {"text": _tr("tg.main.btn_edit"), "callback_data": "heard_edit"},
                    ],
                ]
            await self.send_message(
                chat_id,
                _tr("tg.mainx.heard", text=html.escape(transcript)),
                parse_mode="HTML",
                keyboard=heard_kb,
            )
            detected_lang = (result.language or "") if hasattr(result, "language") else ""
            return transcript, detected_lang

        except Exception as e:
            logger.error("Voice transcription error: %s", e)
            await self.send_message(
                chat_id,
                _tr("tg.main.voice_error"),
                parse_mode=None,
            )
            return None, ""
        finally:
            if _recording_task and not _recording_task.done():
                _recording_task.cancel()
                try:
                    await _recording_task
                except asyncio.CancelledError:
                    pass  # task cancelled; expected during shutdown
            if tmp_path and _os.path.exists(tmp_path):
                try:
                    _os.remove(tmp_path)
                except OSError:
                    pass  # best-effort cleanup

    # ── the two helpers the delegated voice methods reach for ───────────────────
    #
    # `_transcribe_audio_file` below hands `self` to TelegramVoiceMixin, and TelegramChannel
    # does NOT inherit that mixin (runtime MRO is [TelegramChannel, object]). So every
    # `self._helper()` inside the mixin resolves HERE, not on the mixin -- and these two were
    # missing. The mixin caught the AttributeError, logged it at WARN and returned, so the
    # Telegram transcribe action silently produced nothing:
    #
    #   WARN  _transcribe_audio_file: get_file_path failed:
    #         'TelegramChannel' object has no attribute '_get_file_path'
    #
    # Same shape as the BUG-22 stub below: the mixin owns the implementation, this class owns
    # a binding for it. Adding them here fixes every mixin method that calls them, rather than
    # one call site.

    async def _handle_courrier(self, chat_id: int, text: str = "", **_: Any) -> None:
        """`/courrier` typed alone — explain the gesture (the intake itself runs on the
        captioned photo/document, see ``telegram_courrier``)."""
        from navig.gateway.channels.telegram_courrier import help_text, paper_space

        await self.send_message(chat_id, help_text(paper_space()), parse_mode="HTML")

    async def _get_file_path(self, file_id: str) -> str:
        """Telegram file_path for *file_id* — delegated to TelegramVoiceMixin."""
        from navig.gateway.channels.telegram_voice import TelegramVoiceMixin

        return await TelegramVoiceMixin._get_file_path(self, file_id)

    def _build_file_url(self, file_path: str) -> str:
        """Download URL for a Telegram file_path.

        Deliberately NOT delegated to the mixin, unlike its sibling above. The mixin's copy
        reads ``self._bot_token``, and this class stores the token as ``self.bot_token`` --
        so delegating would resolve the method and then fail one step later on the attribute.
        Built here from the channel's own attribute, the same way lines ~3781 and ~4252
        already do it.
        """
        return f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"

    async def _transcribe_audio_file(
        self,
        chat_id: int,
        file_id: str,
        is_voice: bool = False,
        task_view: object | None = None,
    ) -> str | None:
        """Delegate audio-file STT transcription to TelegramVoiceMixin.

        BUG-22 fix: TelegramChannel does not inherit TelegramVoiceMixin; this
        stub makes ``self.channel._transcribe_audio_file(...)`` calls from
        ``telegram_keyboards.py`` (transcribe / lang actions) work.
        """
        try:
            from navig.gateway.channels.telegram_voice import TelegramVoiceMixin

            return await TelegramVoiceMixin._transcribe_audio_file(
                self, chat_id, file_id, is_voice=is_voice, task_view=task_view
            )
        except Exception as _e:  # noqa: BLE001
            import logging

            logging.getLogger("navig").warning("_transcribe_audio_file delegation failed: %s", _e)
            return None

    def _select_tts_provider(self):
        """Best available TTS provider + ordered fallbacks for voice replies.

        Prefers keyed providers the user actually has (Deepgram/OpenAI, resolved
        from the vault), then keyless Edge. Returns ``(primary, [fallbacks])``;
        ``synthesize()`` tries them in order until one succeeds.
        """
        from navig.voice.tts import TTS as _T
        from navig.voice.tts import TTSProvider as _P

        order = []
        # Xiaomi MiMo first when keyed: official endpoint, FREE during the
        # promo (measured live 2026-10-13) — the operator's chosen primary
        # voice. Falls to Fish Audio → Deepgram → OpenAI → Edge as keyed.
        if _T._resolve_api_key("mimo", "MIMO_API_KEY"):
            order.append(_P.MIMO)
        # OpenRouter Fish Audio when keyed: free-tier-friendly pricing and the
        # operator's second voice engine — a keyed provider ahead of the paid
        # ones follows the same "keyed providers first" rule.
        if _T._resolve_api_key("openrouter", "OPENROUTER_API_KEY"):
            order.append(_P.OPENROUTER)
        if _T._resolve_api_key("deepgram", "DEEPGRAM_API_KEY"):
            order.append(_P.DEEPGRAM)
        if _T._resolve_api_key("openai", "OPENAI_API_KEY"):
            order.append(_P.OPENAI)
        try:
            import edge_tts  # noqa: F401, PLC0415

            order.append(_P.EDGE)
        except Exception:  # noqa: BLE001
            pass
        if not order:
            order = [_P.EDGE]  # last resort; errors cleanly if edge-tts isn't installed
        return order[0], order[1:]

    async def _maybe_send_as_checklist(
        self,
        chat_id: int,
        markdown: str,
        original_query: str,
        keyboard: list | dict | None,
        *,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Send *markdown* as a native checklist if enabled and it qualifies, else None.

        None means "not sent -- use the ordinary path", covering: feature off, the reply
        is not a list, no business connection (the Bot API sends checklists only on
        behalf of one), or ``sendChecklist`` failed. The caller falls through to HTML in
        every one of those cases, so an unavailable API costs one debug line, never a
        lost reply.
        """
        from navig.core.coerce import coerce_bool
        from navig.gateway.channels.telegram_checklist import (
            TelegramChecklistMixin,
            _derive_checklist_title,
            extract_task_list,
            should_send_as_checklist,
        )

        cfg = TelegramChecklistMixin._get_checklist_config(self)
        if not coerce_bool(cfg.get("checklist_enabled", False), default=False):
            return None
        if not should_send_as_checklist(markdown):
            return None
        tasks = extract_task_list(markdown)
        if not tasks:
            return None
        title = _derive_checklist_title(markdown, original_query)
        return await TelegramChecklistMixin._try_send_checklist(
            self, chat_id, title, tasks, keyboard=keyboard,
            business_connection_id=business_connection_id,
        )

    async def _maybe_send_voice(
        self,
        chat_id: int,
        user_id: int,
        is_group: bool,
        text: str,
    ) -> None:
        """Synthesize a TTS voice reply and send it as a Telegram voice message.
        Non-fatal: the text reply has already been delivered before this is called.
        Skipped for group chats, users who have opted out via /voiceoff, and when the
        Voice notes extension is switched off.
        """
        if not HAS_VOICE or is_group or not _voice_extension_on():
            return

        # Two surfaces set this and they used to disagree. `/voiceon` writes SESSION
        # metadata (per chat); the Deck's audio toggle and the natural-language path
        # ("turn on voice replies") write AudioConfig (per user). Only session metadata was
        # ever read here, so flipping the Deck switch did nothing -- and the Deck reads its
        # own store back, so it showed ON and looked applied.
        #
        # Tri-state, mirroring the precedent in telegram_commands.py's settings summary: a
        # per-chat override WINS when it exists, and the per-user preference is the default
        # underneath it. `False` as the metadata default cannot express that -- it makes
        # "explicitly off" and "never set" the same value.
        #
        # Default is still OFF: AudioConfig.voice_replies_enabled defaults to False, so a
        # user who has touched neither surface is never surprised by audio.
        if not HAS_SESSIONS:
            return
        try:
            sm = get_session_manager()
            voice_on = sm.get_session_metadata(
                chat_id, user_id, "voice_replies_enabled", None, is_group=is_group
            )
        except Exception:  # noqa: BLE001
            return
        if voice_on is None:
            try:
                from navig.gateway.channels.audio_menu.state import load_config

                # Cached per user after the first read, so this is a dict lookup on the
                # per-message path rather than disk I/O.
                voice_on = load_config(user_id).voice_replies_enabled
            except Exception:  # noqa: BLE001
                return
        if not voice_on:
            return

        tts_text = self._prepare_for_tts(text)
        if not tts_text:
            return

        # Pick a TTS provider that's actually usable — keyed providers the user has
        # (Deepgram/OpenAI, resolved from the vault) first, keyless Edge last.
        # synthesize() walks [provider] + fallback_providers until one succeeds.
        provider, fallbacks = self._select_tts_provider()
        tts_result = None
        try:
            tts = _TTS(_TTSConfig(provider=provider, fallback_providers=fallbacks))
            tts_result = await tts.synthesize(tts_text)
            if not tts_result.success:
                # "not installed" / "no credentials" are configuration
                # states, not bugs. Demote to debug so a user who hasn't
                # set up TTS doesn't get a warn per voice reply.
                err = str(tts_result.error or "")
                if "not installed" in err or "no credentials" in err.lower() or "no api key" in err.lower():
                    logger.debug("TTS synthesis skipped (no provider configured): %s", err)
                else:
                    logger.warning("TTS synthesis failed (non-fatal): %s", err)
                return

            audio_data: bytes | None = tts_result.audio_data
            if audio_data is None and tts_result.audio_path and tts_result.audio_path.exists():
                audio_data = tts_result.audio_path.read_bytes()

            if not audio_data:
                logger.warning("TTS returned empty audio (non-fatal)")
                return

            await self.send_voice(chat_id, audio_data)

        except Exception as e:
            logger.warning("Voice reply failed (non-fatal): %s", e)
        finally:
            try:
                if tts_result and tts_result.audio_path and tts_result.audio_path.exists():
                    tts_result.audio_path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

    def _prepare_for_tts(self, text: str, max_chars: int = 500) -> str:
        """Strip markdown and code blocks from text before sending to TTS."""
        import re

        # Remove fenced code blocks
        text = re.sub(r"```[\s\S]*?```", "", text)
        # Remove inline code
        text = re.sub(r"`[^`]+`", "", text)
        # Remove URLs
        text = re.sub(r"https?://\S+", "", text)
        # Strip bold/italic/underline markers
        text = re.sub(r"[*_~]{1,3}", "", text)
        # Remove markdown headers
        text = re.sub(r"^#+\s*", "", text, flags=re.MULTILINE)
        # Collapse whitespace
        text = re.sub(r"\s+", " ", text).strip()
        # Truncate at word boundary
        if len(text) > max_chars:
            text = text[:max_chars].rsplit(" ", 1)[0] + "…"
        return text

    @staticmethod
    def _reply_is_block_rich(md: str) -> bool:
        """True when *md* carries block structure that rich messages render better
        than flat HTML — a table, a horizontal divider, a section heading, or a
        long/expandable blockquote.

        Drives the ``sendRichMessage`` routing in :meth:`_send_response`; that call
        falls back to this same HTML render on servers without rich support, so a
        false positive costs nothing and a false negative just keeps the HTML path.
        """
        if not md or len(md) > 32768:
            return False
        # Markdown table: several pipes plus a |---|--- separator row.
        if (
            md.count("|") >= 4
            and re.search(r"^\s*\|", md, re.M)
            and re.search(r"^[\s|:-]*-{2,}[\s|:-]*$", md, re.M)
        ):
            return True
        # Horizontal divider  ---  ***  ___
        if re.search(r"^\s*([-*_])\1{2,}\s*$", md, re.M):
            return True
        # Section heading  ## Heading
        if re.search(r"^#{1,6}\s+\S", md, re.M):
            return True
        # Explicit ">!" expandable marker, or a 4+ line blockquote
        if ">! " in md or re.search(r"(?:^\s*>.*\n){4,}", md, re.M):
            return True
        return False

    async def _send_response(
        self,
        chat_id: int,
        response: str,
        original_text: str = "",
        user_id: int = 0,
        is_group: bool = False,
        extra_krow: list | None = None,
        prebuilt_keyboard: list | None = None,
        is_deep: bool = False,
    ) -> None:
        """Send a response with template limits, optional keyboard, and voice reply."""
        # Strip internal LLM reasoning tags before any further processing
        response = self._strip_internal_tags(response)
        # Strip EXPLORE_Q: marker from ALL paths and capture questions for buttons.
        # _handle_reason extracts them before calling us (explore_questions kwarg on build()).
        # Every other path (TALK, ACT, …) lands here — extract once, reuse below.
        _explore_qs: list[str] = []
        if HAS_KEYBOARDS:  # no case-sensitive pre-check — the regex decides
            try:
                from navig.gateway.channels.telegram_keyboards import extract_explore_questions
                response, _explore_qs = extract_explore_questions(response)
            except Exception:  # noqa: BLE001
                pass  # best-effort; never block the reply
        # Keep the raw markdown for the rich-message path — sendRichMessage renders
        # it natively (tables, headings, dividers, collapsible detail); the HTML
        # render below is both the classic path and the rich fallback.
        response_md = response
        # Convert standard Markdown (**bold**, ## heading) to Telegram HTML
        response = TelegramChannel._md_to_html(response)
        parts = None
        if HAS_TEMPLATES:
            try:
                from navig.agent.proactive.user_state import get_user_state_tracker

                verbosity = get_user_state_tracker().get_preference("verbosity", "normal")
            except Exception:
                verbosity = "normal"
            fmt = enforce_response_limits(response, verbosity=verbosity, is_deep=is_deep)
            response = fmt.text
            parts = fmt.parts

        keyboard = prebuilt_keyboard  # caller may supply an already-built keyboard
        if keyboard is None and self._kb_builder:
            try:
                keyboard = self._kb_builder.build(
                    ai_response=response,
                    user_message=original_text,
                    message_id=0,
                    explore_questions=_explore_qs,
                )
            except Exception as kb_err:
                logger.debug("Keyboard build failed: %s", kb_err)
        if extra_krow:
            # `keyboard` is a BARE list-of-rows (list[list[dict]]) from the builder /
            # prebuilt_keyboard, or None — never a {"inline_keyboard": ...} markup dict.
            # The send helpers wrap it. Append extra_krow as one more row; wrapping it
            # in a dict here made the helper double-wrap → Telegram 400 "inline_keyboard
            # must be of type Array".
            keyboard = [*keyboard, extra_krow] if keyboard else [extra_krow]

        last_result: dict | None = None
        rich_sent = False
        # Document-grade path: a single, block-structured reply (table / divider /
        # heading / long quote) goes via sendRichMessage, which renders the markdown
        # natively and, on servers without rich support, degrades to the same HTML
        # send (learned + cached, so only the first such reply pays a round-trip).
        # Verbosity-split replies (parts > 1) keep the classic multi-part HTML path.
        if (
            (not parts or len(parts) <= 1)
            and self._rich_messages_enabled()
            and self._reply_is_block_rich(response_md)
        ):
            try:
                last_result = await self.send_rich_message(
                    chat_id, markdown=response_md, keyboard=keyboard,
                )
                rich_sent = last_result is not None
            except Exception as exc:  # noqa: BLE001 — never let rich break the reply
                logger.debug("rich reply failed, using HTML: %r", exc)

        if not rich_sent:
            if parts and len(parts) > 1:
                for i, part in enumerate(parts):
                    is_last = i == len(parts) - 1
                    r = await self._send_html_with_fallback(
                        chat_id,
                        part,
                        keyboard=keyboard if is_last else None,
                    )
                    if is_last:
                        last_result = r
            else:
                # Native-checklist path: a single reply that is mostly list items goes up
                # as a tappable checklist, the same shape as the rich path above -- gated,
                # tried, and falling through to the HTML send on any failure. Detection
                # runs on the RAW MARKDOWN (bullets / "1." numbering), not the HTML
                # render. The reply's keyboard rides along; dropping it was the reason
                # this could not be a plain call to the mixin's _send_smart_reply.
                #
                # This was unreachable from the day it was written: HAS_CHECKLIST was set
                # and never read, TelegramChecklistMixin had no method on this class, and
                # the Deck rendered a toggle for it. Opt-in now (see the mixin's config).
                checklist_sent = False
                if HAS_CHECKLIST:
                    try:
                        r = await self._maybe_send_as_checklist(
                            chat_id, response_md, original_text, keyboard
                        )
                        if r is not None:
                            last_result = r
                            checklist_sent = True
                    except Exception as exc:  # noqa: BLE001 -- never let it break the reply
                        logger.debug("checklist upgrade failed, using HTML: %r", exc)
                if not checklist_sent:
                    # Single send. send_message's length guard splits an over-length HTML
                    # body tag-safely at the 4096 limit (keyboard rides the last part), so
                    # no naive character slicing that could sever a <pre>/<blockquote> tag.
                    last_result = await self._send_html_with_fallback(
                        chat_id, response, keyboard=keyboard
                    )

        # Record (sent_msg_id → original_query, reply_text) for reaction lookups
        if HAS_SESSIONS and last_result and isinstance(last_result, dict) and original_text:
            _sent_mid = last_result.get("message_id")
            if _sent_mid:
                try:
                    _sm = get_session_manager()
                    _sm.record_bot_reply(chat_id, int(_sent_mid), original_text, response)
                except Exception:  # noqa: BLE001
                    pass  # best-effort; failure is non-critical

        # Voice reply — non-fatal; user already has the text
        await self._maybe_send_voice(chat_id, user_id, is_group, response)

    def _is_debug_mode(self, user_id: int) -> bool:
        """Return True if user has activated /trace debug on."""
        return user_id in getattr(self, "_debug_users", set())

    @staticmethod
    def _debug_users_path():
        """Path of the persisted debug-users set."""
        from navig.platform import paths

        return paths.config_dir() / "telegram_debug_users.json"

    def _load_debug_users(self) -> set:
        """Load persisted debug-user ids (best-effort; empty on any problem)."""
        try:
            from navig.core.json_io import load_json_safe

            raw = load_json_safe(self._debug_users_path(), default=[])
            return {int(u) for u in (raw or []) if str(u).lstrip("-").isdigit()}
        except Exception as exc:  # noqa: BLE001
            logger.debug("debug-users load skipped: %s", exc)
            return set()

    def _set_debug_mode(self, user_id: int, on: bool) -> None:
        """Enable/disable debug for one user and persist the change atomically."""
        if on:
            self._debug_users.add(user_id)
        else:
            self._debug_users.discard(user_id)
        try:
            from navig.core.json_io import atomic_write_json

            atomic_write_json(sorted(self._debug_users), self._debug_users_path())
        except Exception as exc:  # noqa: BLE001
            logger.debug("debug-users persist skipped: %s", exc)

    def _resolve_model_name(self, metadata: dict) -> str:
        """Best-effort: resolve the active model name for footer display."""
        # 1. Gateway may have set it during routing
        model = metadata.get("resolved_model", "")
        if model:
            return model

        # 2. LLMModeRouter
        try:
            from navig.llm.router import get_llm_router

            router = get_llm_router()
            if router:
                tier = metadata.get("tier_override", "")
                mode_map = {
                    "small": "small_talk",
                    "big": "big_tasks",
                    "coder_big": "coding",
                    "": "big_tasks",
                }
                mode_name = mode_map.get(tier, "big_tasks")
                mc = router.modes.get_mode(mode_name)
                if mc:
                    return f"{mc.provider}:{mc.model}"
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        return ""

    @staticmethod
    def _fmt_provider(name: str) -> str:
        """Normalise provider name for display — renames legacy aliases to canonical."""
        return {
            "forge_copilot": "bridge",
            "bridge_copilot": "bridge",
            "mcp_bridge": "bridge",
        }.get(name, name)

    async def _handle_status(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
    ) -> None:
        """Delegate to canonical status screen handler used by menu navigation."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_status(
            self,
            chat_id,
            user_id=user_id,
            message_id=message_id,
        )

    async def _status_snapshot(self, chat_id: int, user_id: int = 0) -> dict:
        """Delegate the snapshot collector (runtime MRO is [TelegramChannel, object])."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._status_snapshot(self, chat_id, user_id)

    async def _handle_status_detail(
        self,
        chat_id: int,
        user_id: int = 0,
        *,
        kind: str = "brain",
        message_id: int | None = None,
    ) -> None:
        """Delegate one /status detail card (brain | genesis | self)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_status_detail(
            self,
            chat_id,
            user_id=user_id,
            kind=kind,
            message_id=message_id,
        )

    async def _handle_ping(
        self,
        chat_id: int,
        user_id: int = 0,
    ) -> None:
        """Delegate to canonical heartbeat handler (/ping)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_ping(self, chat_id, user_id=user_id)

    async def _handle_testing(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
    ) -> None:
        """Delegate to the campaign control centre (/testing).

        The screens live in the navig-distribution plugin; this shim is what makes the
        registry entry reachable at all. Without it `/testing` resolved to ``None`` and
        the command did nothing — silently, because a missing handler is not an error.
        """
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_testing(self, chat_id, user_id=user_id, text=text)

    async def _handle_spaces(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """Delegate to canonical spaces screen handler used by menu navigation."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_spaces(
            self,
            chat_id,
            user_id=user_id,
            text=text,
            message_id=message_id,
        )

    async def _handle_intake(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """Delegate to canonical intake handler used by menu navigation."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_intake(
            self,
            chat_id,
            user_id,
            text=text,
            message_id=message_id,
        )

    async def _probe_bridge_grid(self) -> tuple[bool, str]:
        """Delegate bridge probe helper required by provider/model screens."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._probe_bridge_grid(self)

    def _provider_vault_validation_status(self, manifest) -> tuple[bool, bool]:
        """Delegate vault-key validation used by provider list rendering."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._provider_vault_validation_status(self, manifest)

    def _get_vault(self):
        """Delegate vault access used by provider verification helpers."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._get_vault(self)

    def _list_enabled_providers(self) -> list:
        """Delegate provider list used by the /provider hub."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._list_enabled_providers(self)

    def _verify_provider(self, manifest):
        """Delegate single-provider verification used by the /provider hub."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._verify_provider(self, manifest)

    def _get_provider_info(self, provider_id: str):
        """Delegate provider manifest lookup used by activation flows."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._get_provider_info(self, provider_id)

    def _get_navigation_store(self) -> dict[int, dict[str, Any]]:
        """Delegate navigation store helper for single-message Telegram UX."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._get_navigation_store(self)

    def _get_navigation_state(self, chat_id: int) -> dict[str, Any]:
        """Delegate navigation state helper for single-message Telegram UX."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._get_navigation_state(self, chat_id)

    def _reset_navigation_state(
        self,
        chat_id: int,
        message_id: int | None = None,
    ) -> dict[str, Any]:
        """Delegate nav reset helper used by /start."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._reset_navigation_state(
            self,
            chat_id,
            message_id=message_id,
        )

    async def _show_provider_model_picker(
        self,
        chat_id: int,
        prov_id: str,
        page: int = 0,
        selected_tier: str = "s",
        message_id: int | None = None,
        show_models: bool = False,
    ) -> None:
        """Delegate to the canonical tier-first model picker in TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._show_provider_model_picker(
            self,
            chat_id,
            prov_id,
            page=page,
            selected_tier=selected_tier,
            message_id=message_id,
            show_models=show_models,
        )

    async def _show_provider_activation_confirmation(
        self,
        chat_id: int,
        prov_id: str,
        defaults: dict[str, str],
        message_id: int | None = None,
    ) -> None:
        """Delegate to provider activation confirmation screen."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._show_provider_activation_confirmation(
            self,
            chat_id,
            prov_id,
            defaults,
            message_id=message_id,
        )

    async def _show_models_provider_picker(
        self,
        chat_id: int,
        message_id: int | None = None,
    ) -> None:
        """Delegate to models provider picker screen."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._show_models_provider_picker(
            self,
            chat_id,
            message_id=message_id,
        )

    async def _show_models_tier_summary(
        self,
        chat_id: int,
        prov_id: str,
        message_id: int | None = None,
    ) -> None:
        """Delegate to models tier summary screen."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._show_models_tier_summary(
            self,
            chat_id,
            prov_id,
            message_id=message_id,
        )

    async def _resolve_provider_models(self, prov_id: str, manifest=None) -> list[str]:
        """Delegate provider model resolution used by activation/model pickers."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._resolve_provider_models(
            self,
            prov_id,
            manifest=manifest,
        )

    @staticmethod
    def _select_curated_tier_defaults(prov_id: str, models: list[str]) -> dict[str, str]:
        """Delegate curated tier defaults selection used by provider activation callbacks."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._select_curated_tier_defaults(prov_id, models)

    def _persist_hybrid_router_assignments(self, router_cfg) -> None:
        """Delegate hybrid router assignment persistence helper."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        TelegramCommandsMixin._persist_hybrid_router_assignments(self, router_cfg)

    def _update_llm_mode_router(self, provider_id: str, tier_models: dict[str, str]) -> None:
        """Delegate primary LLM mode-router update helper."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        TelegramCommandsMixin._update_llm_mode_router(self, provider_id, tier_models)

    async def _show_models_model_list(
        self,
        chat_id: int,
        prov_id: str,
        tier_code: str,
        page: int = 0,
        message_id: int | None = None,
    ) -> None:
        """Delegate to paginated model list screen."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._show_models_model_list(
            self,
            chat_id,
            prov_id,
            tier_code,
            page=page,
            message_id=message_id,
        )

    # ── Slash command handlers missing from initial delegation pass ───────────

    async def _handle_trace_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
    ) -> None:
        """Delegate /trace command (debug on|off toggle + trace view)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_trace_cmd(
            self, chat_id=chat_id, user_id=user_id, text=text
        )

    async def _handle_restart_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        metadata: dict | None = None,
    ) -> None:
        """Delegate /restart command."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_restart_cmd(
            self, chat_id=chat_id, user_id=user_id, text=text, metadata=metadata
        )

    async def _handle_skill_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        metadata: dict | None = None,
    ) -> None:
        """Delegate /skill command."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_skill_cmd(
            self, chat_id=chat_id, user_id=user_id, text=text, metadata=metadata
        )

    # ── Callback handlers missing from initial delegation pass ────────────────

    async def _handle_nl_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        user_id: int,
    ) -> None:
        """Delegate nl_yes / nl_cancel / nl_pick:* NL confirm/cancel callbacks."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_nl_callback(
            self, cb_id, cb_data, chat_id, user_id
        )

    async def _handle_status_fix_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        user_id: int,
    ) -> None:
        """Delegate stfix:* setup-fix callbacks from /status readiness panels."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_status_fix_callback(
            self, cb_id, cb_data, chat_id, user_id
        )

    # ── Secondary helper stubs (BUGs 23-30: called by already-delegated methods) ─

    def _runtime_state_with_context(
        self,
        user_id: int,
        chat_id: int,
        context: dict[str, Any],
    ) -> None:
        """Delegate runtime AI-state persistence for NL/intake flows."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        TelegramCommandsMixin._runtime_state_with_context(self, user_id, chat_id, context)

    def _apply_intake_to_space_docs(self, space: str, answers: dict[str, str]) -> Any:
        """Delegate intake answer → space doc writer."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._apply_intake_to_space_docs(self, space, answers)

    async def _handle_nl_command_pick(
        self,
        chat_id: int,
        user_id: int,
        command: str,
    ) -> str:
        """Delegate NL confirmed-command executor (nl_pick:*)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_nl_command_pick(
            self, chat_id, user_id, command
        )

    async def _run_nl_intent(
        self,
        chat_id: int,
        user_id: int,
        intent: str,
        space: str,
        *,
        command: str = "",
        args: str = "",
        is_group: bool = False,
        username: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Delegate NL intent executor (space / intake / command / freetext)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._run_nl_intent(
            self,
            chat_id,
            user_id,
            intent,
            space,
            command=command,
            args=args,
            is_group=is_group,
            username=username,
            metadata=metadata,
        )

    def _load_recent_messages(self, user_id: int, chat_id: int = 0) -> list:
        """Delegate recent-message loader for /trace snapshot."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._load_recent_messages(self, user_id, chat_id)

    def _refresh_ai_runtime_after_router_update(self) -> None:
        """Delegate AI-runtime refresh after LLM router changes."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        TelegramCommandsMixin._refresh_ai_runtime_after_router_update(self)

    @staticmethod
    def _mark_chat_onboarding_step(step_id: str) -> None:
        """Delegate onboarding-step marker (static)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        TelegramCommandsMixin._mark_chat_onboarding_step(step_id)

    @staticmethod
    def _is_cli_command_success(response: str) -> bool:
        """Delegate CLI response success checker (static)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._is_cli_command_success(response)

    @staticmethod
    def _has_host_connectivity_confirmation(response: str) -> bool:
        """Delegate host-connectivity confirmation detector (static)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._has_host_connectivity_confirmation(response)

    # ── Core message-flow handlers (BUGs 18-21: were guarded by AttributeError) ───

    async def _handle_pending_api_key_input(
        self,
        chat_id: int,
        user_id: int,
        text: str,
    ) -> bool:
        """Delegate pending API-key onboarding input handling."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_pending_api_key_input(
            self, chat_id, user_id, text
        )

    async def _handle_pending_journal_input(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None,
        dictated: bool = False,
    ) -> bool:
        """Delegate the journal reply owed after the check-in card closed the day."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_pending_journal_input(
            self, chat_id, text, reply_to_message_id, dictated
        )

    async def _handle_pending_body_input(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None,
    ) -> bool:
        """Consume a typed answer to the weigh-in or treatment-note prompt.

        Consumes ONLY when the message is a reply to the exact prompt this chat
        is waiting on. That strictness is the whole safety property: without it a
        bare "87.4" typed for any other reason would be swallowed into the body
        record instead of being answered, and — worse — an ordinary sentence
        would be filed as a treatment note.

        Returns False on anything unexpected so the message continues down the
        normal chain; a bug here must not make the bot deaf.
        """
        pending_ok = False
        try:
            from navig.spaces import body_metrics as bm  # noqa: PLC0415

            pending = bm.pending_prompt(chat_id)
            if pending is None:
                return False
            _kind, _day, prompt_id = pending
            if not reply_to_message_id or reply_to_message_id != prompt_id:
                return False
            pending_ok = True

            from navig.telegram import body_actions as ba  # noqa: PLC0415

            confirmation = ba.consume_reply(chat_id, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("body check-in reply failed (chat=%s): %s", chat_id, exc)
            # The question was ours, so say something rather than going silent —
            # a prompt that swallows the answer with no reply is the failure the
            # disk-backed prompt exists to prevent.
            if pending_ok:
                await self.send_message(chat_id, _tr("tg.main.record_failed"))
                return True
            return False

        if confirmation is None:
            return False

        # Settling the prompt is CLEANUP, not the receipt. The two were one step,
        # and that is what made an answered weigh-in look ignored.
        #
        # The prompt is sent with force_reply, and Telegram clients re-arm that
        # reply box after a restart, quoting the original text — so while that
        # message EXISTS, an already-answered check-in looks like it is being
        # asked again. Deleting it is the only thing that disarms the box;
        # rewriting it, which is all this used to do, changes the text the client
        # quotes but leaves the box pointed at the same message id. Measured
        # 2026-09-27: not one edit was rejected in the log, and the operator was
        # still looking at the morning's question that afternoon.
        #
        # ⚠ It cannot double as the acknowledgement, because an edit is invisible
        # in every client that matters: it raises no notification and does not
        # move the message to the bottom of the chat. Measured on the operator's
        # own chat — they answered 125, the edit did not land, and the next thing
        # they saw was an unrelated cron reminder five minutes later; the reply
        # read as discarded. Their weight WAS recorded. The same silence occurs
        # when the edit SUCCEEDS and anything arrives afterwards, which #1318 did
        # not cover: it only rescued the failing edit.
        receipt = f"✅ {confirmation}"
        finished = None
        # The text the prompt is rewritten to if it cannot be deleted; None keeps it.
        retire: str | None = None
        try:
            from navig.spaces import body_metrics as _bm  # noqa: PLC0415
            from navig.telegram import body_actions as _ba  # noqa: PLC0415

            # Settle only an ANSWERED prompt: consume_reply keeps it open on an
            # unreadable answer or a first implausible jump, and rewriting it to
            # "recorded" then would make the needed retry look unnecessary. And
            # show the value recorded for THIS prompt's day -- not the newest
            # reading, which may belong to a later day.
            _target = _bm.resolve_target(chat_id)
            _answered = _bm.pending_prompt(chat_id) != (_kind, _day, prompt_id)
            _value = _bm.value_on(_target, _day) if _answered else None
            if _kind == "weigh" and _answered and _value is None:
                # Answered without a reading (skip): retire the armed reply box;
                # the receipt stays the "skipped" text, not a value.
                retire = receipt
            elif _kind == "weigh" and _value is not None:
                # The rewritten prompt used to be where the 7-day average was shown.
                # Deleting it would drop that, so the receipt -- the one message that
                # survives -- carries it instead. `settled_text` already leads with the tick.
                receipt = retire = _ba.settled_text(_target, _day, _value)
            elif _kind == "note":
                # The treatment note is the weekly card's third answer. Redraw the
                # card so it shows it, and when this note finished the week, the
                # completion IS the receipt — one message, not "saved" plus a
                # second "all done" right under it.
                finished = await _ba.after_note(self, chat_id, _day)
                if finished:
                    receipt = finished
        except Exception as exc:  # noqa: BLE001
            logger.warning("settling the body check-in prompt failed: %s", exc)

        # ALWAYS acknowledge, whatever happened to the prompt. One new message per
        # answer — the same receipt the "note" branch has always produced, since it
        # never had an edit to hide behind.
        from navig.telegram import chat_tidy  # noqa: PLC0415

        with chat_tidy.routine("body"):
            sent = await self.send_message(chat_id, receipt)
        if finished and not sent:
            # `after_note` claimed the week's completion; it never arrived, so give
            # the claim back rather than losing the once-per-week notice for good.
            try:
                from navig.spaces import body_metrics as _bm  # noqa: PLC0415

                _bm.unclaim_weekly_done(chat_id, _day)
            except Exception as exc:  # noqa: BLE001
                logger.warning("body check-in completion unclaim failed: %s", exc)

        if retire is not None:
            # Delete only AFTER the receipt landed: send_message reports a rejection
            # by returning None, and deleting first left neither a receipt nor the
            # prompt. Otherwise — or when the prompt is too old to delete (Telegram
            # refuses a bot delete past 48 h) — rewrite it in place, so something
            # visible says the answer was taken (a rewrite still leaves the box armed).
            try:
                from navig.telegram import body_actions as _ba  # noqa: PLC0415

                if not (sent and await _ba.dismiss_prompt(self, chat_id, prompt_id)):
                    await _ba.settle_prompt(self, chat_id, prompt_id, retire)
            except Exception as exc:  # noqa: BLE001
                logger.warning("settling the body check-in prompt failed: %s", exc)
        return True

    async def _handle_pending_checkin_input(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None,
    ) -> bool:
        """Consume a typed answer to an open check-in question (navig.checkins).

        Only a reply to the exact message id of an OPEN prompt is consumed; any
        other message continues down the chain. Returns False on anything
        unexpected — a bug here must not make the bot deaf.
        """
        if not reply_to_message_id:
            return False
        try:
            from navig.checkins import engine as ci  # noqa: PLC0415
            from navig.checkins import state as ci_state  # noqa: PLC0415

            if ci_state.get_prompt(chat_id, reply_to_message_id) is None:
                return False
            receipt = await ci.consume_reply(self, chat_id, reply_to_message_id, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("check-in reply failed (chat=%s): %s", chat_id, exc)
            await self.send_message(chat_id, _tr("tg.main.record_failed"))
            return True
        if receipt is None:
            return False
        from navig.telegram import chat_tidy  # noqa: PLC0415

        with chat_tidy.routine("checkin"):
            await self.send_message(chat_id, receipt, parse_mode="HTML")
        return True

    async def _handle_eve_pending_reply(
        self,
        chat_id: int,
        user_id: int,
        text: str,
    ) -> bool:
        """Delegate evening-briefing captured reply (shipped / priority)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_eve_pending_reply(
            self, chat_id, user_id, text
        )

    async def _handle_nl_pending_reply(
        self,
        chat_id: int,
        user_id: int,
        text: str,
    ) -> bool:
        """Delegate NL pending confirmation replies (yes / cancel / go)."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_nl_pending_reply(
            self, chat_id, user_id, text
        )

    async def _handle_intake_reply(
        self,
        chat_id: int,
        user_id: int,
        text: str,
    ) -> bool:
        """Delegate /intake guided-reply processing."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_intake_reply(
            self, chat_id, user_id, text
        )

    async def _handle_natural_language_request(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        is_group: bool = False,
        username: str = "",
        metadata: dict | None = None,
    ) -> bool:
        """Delegate natural-language → command intent resolver."""
        # "send an sms to Alex …" → a DRAFT card with ✅ Send / ✖ Cancel. It never sends
        # by itself: navig.telegram.send_drafts only sends on the asker's own tap, once.
        # Private chats only (nobody in a group can draft a message on the owner's
        # behalf), and only while the Messaging extension is on.
        if not is_group:
            try:
                from navig.gateway.channels.telegram_extensions import is_enabled
                from navig.gateway.channels.telegram_messaging_mixin import (
                    TelegramMessagingMixin,
                )

                if is_enabled("messaging") and await TelegramMessagingMixin._try_nl_messaging_intent(
                    self, chat_id, text, metadata, user_id=user_id
                ):
                    return True
            except Exception as exc:  # noqa: BLE001 — never block the normal reply path
                logger.debug("messaging draft intent skipped: %s", exc)

        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_natural_language_request(
            self,
            chat_id,
            user_id,
            text,
            is_group=is_group,
            username=username,
            metadata=metadata,
        )

    @staticmethod
    def _sniff_reminder_intent(text: str) -> str | None:
        """Delegate multilingual reminder-intent sniffing used by NL flow."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._sniff_reminder_intent(text)

    async def _handle_remindme(self, chat_id: int, user_id: int, text: str) -> None:
        """Delegate /remindme execution used by NL short-circuit."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_remindme(self, chat_id, user_id, text)

    def _infer_nl_space_intent(self, text: str) -> tuple[str | None, str | None]:
        """Delegate natural-language space/intake intent inference."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._infer_nl_space_intent(self, text)

    def _detect_space_from_text(self, text: str) -> str | None:
        """Delegate space-name detection from natural language text."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._detect_space_from_text(self, text)

    @staticmethod
    def _nl_phrase_aliases() -> dict[str, tuple[str, ...]]:
        """Delegate NL alias-map lookup for command phrase matching."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._nl_phrase_aliases()

    def _extract_nl_args(self, raw_text: str, phrase: str) -> str:
        """Delegate NL argument-tail extraction from matched phrase."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._extract_nl_args(self, raw_text, phrase)

    def _resolve_nl_command_intent(self, text: str) -> dict[str, Any] | None:
        """Delegate NL command intent resolution against slash registry."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._resolve_nl_command_intent(self, text)

    def _suggest_nl_commands(self, text: str, limit: int = 3) -> list[dict[str, str]]:
        """Delegate NL fallback suggestion ranking."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._suggest_nl_commands(self, text, limit=limit)

    def _nl_command_keyboard(
        self,
        commands: list[dict[str, Any]],
        *,
        limit: int = 3,
    ) -> list[list[dict[str, str]]]:
        """Delegate NL suggestion keyboard rendering."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._nl_command_keyboard(self, commands, limit=limit)

    async def _queue_nl_risky_command_confirmation(
        self,
        chat_id: int,
        user_id: int,
        command: str,
        args: str,
    ) -> None:
        """Delegate risky NL command confirmation queueing."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._queue_nl_risky_command_confirmation(
            self,
            chat_id=chat_id,
            user_id=user_id,
            command=command,
            args=args,
        )

    async def _execute_nl_registry_command(
        self,
        chat_id: int,
        user_id: int,
        command: str,
        args: str,
        text: str,
        *,
        is_group: bool = False,
        username: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Delegate NL-resolved slash command execution."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._execute_nl_registry_command(
            self,
            chat_id=chat_id,
            user_id=user_id,
            command=command,
            args=args,
            text=text,
            is_group=is_group,
            username=username,
            metadata=metadata,
        )

    async def _execute_nl_pending_after_delay(
        self,
        chat_id: int,
        user_id: int,
        pending_id: str,
        delay_seconds: int = 3,
    ) -> None:
        """Delegate delayed NL pending-action execution."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._execute_nl_pending_after_delay(
            self,
            chat_id=chat_id,
            user_id=user_id,
            pending_id=pending_id,
            delay_seconds=delay_seconds,
        )

    # ── Voice toggle handlers (BUGs 16-17: hardcoded slash route, no guard) ───────

    async def _handle_debug(self, chat_id: int) -> None:
        """Delegate /debug handler to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_debug(self, chat_id=chat_id)

    async def _handle_trace(
        self, chat_id: int, user_id: int, message_id: int | None = None
    ) -> dict | None:
        """Delegate /trace handler to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_trace(
            self,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
        )

    async def _send_greeting_card(
        self,
        chat_id: int,
        greeting: str,
        *,
        username: str = "",
        tod: str = "morning",
        away: str = "",
        llm: bool = True,
        narrator: Any = None,
    ) -> None:
        """Delegate the /start card to the canonical TelegramCommandsMixin.

        _handle_start runs with ``self`` being the channel (the dispatcher calls the
        mixin unbound), and TelegramChannel does not inherit its mixins - so a helper
        the mixin calls on ``self`` must exist here too, or /start raises
        AttributeError instead of greeting anyone.
        """
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._send_greeting_card(
            self,
            chat_id,
            greeting,
            username=username,
            tod=tod,
            away=away,
            llm=llm,
            narrator=narrator,
        )

    async def _handle_whois(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
        message_id: int | None = None,
    ) -> dict | None:
        """Delegate /whois handler to canonical TelegramCommandsMixin.

        The wh: button branch calls it on the channel, and TelegramChannel does not
        inherit its mixins, so without this binding the re-read button raises
        AttributeError (guarded by tests/gateway/test_telegram_channel_calls_resolve.py).
        """
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return await TelegramCommandsMixin._handle_whois(
            self,
            chat_id=chat_id,
            user_id=user_id,
            text=text,
            metadata=metadata,
            message_id=message_id,
        )

    async def _handle_dns(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
        message_id: int | None = None,
    ) -> None:
        """Delegate /dns to TelegramCommandsMixin: the nt: card re-checks in place."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_dns(
            self,
            chat_id=chat_id,
            user_id=user_id,
            text=text,
            metadata=metadata,
            message_id=message_id,
        )

    async def _handle_ssl(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
        message_id: int | None = None,
    ) -> None:
        """Delegate /ssl to TelegramCommandsMixin: the nt: card re-checks in place."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_ssl(
            self,
            chat_id=chat_id,
            user_id=user_id,
            text=text,
            metadata=metadata,
            message_id=message_id,
        )

    async def _handle_restart(
        self,
        chat_id: int,
        user_id: int,
        metadata: dict,
        arg: str,
    ) -> None:
        """Delegate /restart handler to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_restart(
            self,
            chat_id=chat_id,
            user_id=user_id,
            metadata=metadata,
            arg=arg,
        )


    async def _handle_start(
        self,
        chat_id: int,
        username: str,
        user_id: int = 0,
        prior_last_active: str | None = None,
    ):
        """Delegate to canonical /start flow with nav reset + main screen."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_start(
            self,
            chat_id=chat_id,
            username=username,
            user_id=user_id,
            prior_last_active=prior_last_active,
        )

    async def _handle_help(
        self,
        chat_id: int,
        message_id: int | None = None,
        topic: str | None = None,
    ):
        """Command reference (/help [topic]) from the slash registry."""
        from .telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_help(
            self,
            chat_id=chat_id,
            message_id=message_id,
            topic=topic,
        )

    async def _handle_help_callback(self, cb_data: str, chat_id: int, message_id: int) -> None:
        """Delegate help encyclopedia callback routing to the mixin."""
        from .telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_help_callback(self, cb_data, chat_id, message_id)

    @staticmethod
    def _build_help_home():
        """Delegate help home builder to the mixin."""
        from .telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._build_help_home()

    @staticmethod
    def _generate_help_text(deck_enabled: bool = False) -> str:
        """Delegate /help text generation to TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._generate_help_text(deck_enabled=deck_enabled)

    async def renderScreen(
        self,
        chat_id: int,
        screen_name: str,
        payload: dict[str, Any] | None = None,
        message_id: int | None = None,
        user_id: int = 0,
        username: str = "",
    ) -> None:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin.renderScreen(
            self,
            chat_id=chat_id,
            screen_name=screen_name,
            payload=payload,
            message_id=message_id,
            user_id=user_id,
            username=username,
        )

    async def navigateTo(
        self,
        chat_id: int,
        screen: str,
        *,
        user_id: int = 0,
        username: str = "",
        payload: dict[str, Any] | None = None,
        message_id: int | None = None,
    ) -> None:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin.navigateTo(
            self,
            chat_id=chat_id,
            screen=screen,
            user_id=user_id,
            username=username,
            payload=payload,
            message_id=message_id,
        )

    async def navigateBack(
        self,
        chat_id: int,
        *,
        user_id: int = 0,
        username: str = "",
        message_id: int | None = None,
    ) -> None:
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin.navigateBack(
            self,
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            message_id=message_id,
        )

    def _match_cli_command(self, text: str) -> str | None:
        """Match slash command to a navig CLI string via the registry."""
        from .telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._match_cli_command(self, text)

    async def _handle_cli_command(
        self,
        chat_id: int,
        user_id: int,
        metadata: dict,
        navig_cmd: str,
        message_id: int | None = None,
        explain: bool = False,
    ):
        """Delegate CLI command execution to canonical TelegramCommandsMixin implementation.

        `message_id` is the card a button press came from (the answer then replaces
        it), and `explain` asks for the summary words to sit above the raw output.
        """
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_cli_command(
            self,
            chat_id=chat_id,
            user_id=user_id,
            metadata=metadata,
            navig_cmd=navig_cmd,
            message_id=message_id,
            explain=explain,
        )

    async def _handle_briefing(
        self, chat_id: int, user_id: int, metadata: dict, message_id: int | None = None
    ):
        """Delegate /briefing to canonical TelegramCommandsMixin implementation.

        `message_id` is the message a button press came from: the card then edits
        that message instead of posting a second briefing.
        """
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_briefing(
            self,
            chat_id=chat_id,
            user_id=user_id,
            metadata=metadata,
            message_id=message_id,
        )

    async def _handle_deck(self, chat_id: int):
        """Delegate /deck handler to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_deck(self, chat_id=chat_id)

    async def _handle_skill(
        self,
        chat_id: int,
        user_id: int,
        arg: str,
        metadata: dict,
    ) -> None:
        """Delegate /skill handler to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._handle_skill(
            self,
            chat_id=chat_id,
            user_id=user_id,
            arg=arg,
            metadata=metadata,
        )

    async def _skill_list(self, chat_id: int) -> None:
        """Delegate /skill list rendering to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._skill_list(self, chat_id=chat_id)

    async def _register_commands(self):
        """Register slash commands with Telegram via registry-backed mixin."""
        from .telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._register_commands(self)

    async def _reject_switched_off_command(self, chat_id: int, cmd_bare: str) -> bool:
        """Tell the user a command is switched off, and return True; else False.

        Two switches, two messages: the per-command toggle (Deck → Commands) and the
        per-feature extension gate (/extensions). They have different fixes, and
        pointing at the wrong switch is worse than saying nothing. Locked commands
        bypass both.
        """
        from .telegram_commands import LOCKED_COMMANDS, get_disabled_commands

        if not cmd_bare or cmd_bare in LOCKED_COMMANDS:
            return False
        if cmd_bare in get_disabled_commands():
            await self.send_message(
                chat_id,
                _tr("tg.main.cmd_switched_off", cmd=cmd_bare),
                parse_mode=None,
            )
            return True
        from .telegram_extensions import command_enabled, disabled_notice

        if not command_enabled(cmd_bare):
            await self.send_message(chat_id, disabled_notice(cmd_bare), parse_mode=None)
            return True
        return False

    def _resolve_registry_handler(self, handler_name: str):
        """The callable a registry ``handler`` name runs as, bound to this channel.

        The channel does not inherit its mixins (MRO is ``[TelegramChannel, object]``),
        so a name the channel does not define is looked up on the mixins that own
        registry handlers and bound with ``functools.partial`` -- inside it, ``self``
        IS this channel. Returns None when nothing defines the name.
        """
        import functools

        handler = getattr(self, handler_name, None)
        if handler is not None:
            return handler
        from .telegram_commands import TelegramCommandsMixin

        owners: list[type] = [TelegramCommandsMixin]
        for module, cls_name in (
            ("navig.gateway.channels.telegram_messaging_mixin", "TelegramMessagingMixin"),
            ("navig.gateway.channels.telegram_messengers_mixin", "TelegramMessengersMixin"),
            # /nodes, /leader, /mesh, /switch
            ("navig.gateway.channels.telegram_mesh", "TelegramMeshMixin"),
        ):
            try:
                import importlib

                owners.append(getattr(importlib.import_module(module), cls_name))
            except (ImportError, AttributeError):
                continue
        for owner in owners:
            fn = getattr(owner, handler_name, None)
            if fn is not None:
                return functools.partial(fn, self)
        return None

    async def _dispatch_registry_command(
        self,
        *,
        chat_id: int,
        user_id: int,
        text: str,
        username: str = "",
        metadata: dict | None = None,
        is_group: bool = False,
        session: Any = None,
    ) -> bool:
        """Run a slash command through ``_SLASH_REGISTRY``. True when it was handled.

        The ONE path a typed command and an inline ``nav:cmd:/x`` button share, so a
        button can never drift from what typing the command does. Arguments are
        passed by name, only those the handler declares.
        """
        import inspect

        from .telegram_commands import _SLASH_REGISTRY, bare_command

        cmd_bare = bare_command(text)
        if not cmd_bare:
            return False

        business_chat_only = {"kick", "mute", "unmute", "search"}
        if cmd_bare in business_chat_only and not is_group:
            await self.send_message(
                chat_id,
                _tr("tg.main.business_only"),
                parse_mode=None,
            )
            return True
        if cmd_bare in business_chat_only and not await self._is_group_admin(chat_id, user_id):
            await self.send_message(
                chat_id,
                _tr("tg.main.admin_required"),
                parse_mode=None,
            )
            return True

        entry = next((e for e in _SLASH_REGISTRY if e.command == cmd_bare), None)
        if entry is None or not entry.handler:
            # A plugin command answers only after the platform registry has nothing: a
            # plugin can extend the chat, never shadow it. `register` refuses core names,
            # so a name reaching here is the plugin's own.
            from navig.telegram import plugin_commands  # noqa: PLC0415

            plugin_cmd = plugin_commands.get(cmd_bare)
            if plugin_cmd is None:
                return False
            try:
                params = inspect.signature(plugin_cmd.handler).parameters
                await plugin_cmd.handler(
                    **{
                        k: v
                        for k, v in {
                            "channel": self,
                            "chat_id": chat_id,
                            "user_id": user_id,
                            "username": username,
                            "text": text,
                            "is_group": is_group,
                            "metadata": metadata if metadata is not None else {},
                        }.items()
                        if k in params
                    }
                )
            except Exception:  # noqa: BLE001 — a broken plugin must not reach the model
                logger.exception("plugin command /%s failed", cmd_bare)
                await self.send_message(
                    chat_id,
                    _tr("tg.main.cmd_failed", cmd=cmd_bare),
                    parse_mode=None,
                )
            return True
        handler_func = self._resolve_registry_handler(entry.handler)
        if handler_func is None:
            return False

        available = {
            "chat_id": chat_id,
            "user_id": user_id,
            "username": username,
            "metadata": metadata if metadata is not None else {},
            "is_group": is_group,
            "text": text,
            "session": session,
        }
        params = inspect.signature(handler_func).parameters
        await handler_func(**{k: v for k, v in available.items() if k in params})
        return True

    async def _reply_moved_command(
        self, chat_id: int, cmd: str, *, is_group: bool = False
    ) -> bool:
        """Answer a command that moved to the Mini App with where it lives now.

        True when *cmd* named one. ``/big`` ``/small`` ``/coder`` followed by text are
        one-shot tier prefixes handled before this; only the bare word lands here.
        A ``web_app`` button only works in a private chat, so a group gets the text.
        """
        from .telegram_commands import moved_command_notice

        notice = moved_command_notice(cmd)
        if notice is None:
            return False
        deck_url = None
        if not is_group:
            try:
                deck_url = self._get_deck_url()
            except Exception as exc:  # noqa: BLE001 -- the pointer still reads without a button
                logger.debug("deck url unavailable for moved-command pointer: %s", exc)
        if deck_url:
            await self.send_message(
                chat_id,
                notice,
                parse_mode=None,
                keyboard=[[{"text": _tr("tg.main.btn_open_settings"), "web_app": {"url": deck_url}}]],
            )
        else:
            await self.send_message(chat_id, notice, parse_mode=None)
        return True

    async def _is_group_admin(self, chat_id: int, user_id: int) -> bool:
        """Check if user has admin rights in the current group chat."""
        member = await self._api_call("getChatMember", {"chat_id": chat_id, "user_id": user_id})
        if not isinstance(member, dict):
            return False
        return member.get("status") in {"administrator", "creator"}

    def _get_deck_url(self) -> str | None:
        """Delegate deck URL resolution to canonical TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._get_deck_url(self)

    def _miniapp_deck_base(self) -> str:
        """Delegate to TelegramCommandsMixin — `_get_deck_url` and `_register_commands`
        call it as `self._miniapp_deck_base()`, and inside a delegated mixin method
        `self` is THIS channel, which does not inherit the mixin at runtime."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._miniapp_deck_base(self)

    async def send_command_output(  # noqa: PLR0913 — a send surface, not a model
        self,
        chat_id: int,
        plain_text: str,
        *,
        command: str,
        ai_hint: str | None = None,
        parse_mode: str | None = "HTML",
        keyboard: list[list[dict]] | None = None,
        ai_default: str = "plain",
        reply_to_message_id: int | None = None,
    ) -> dict | None:
        """Send command output honoring the per-command AI/Plain style setting.

        - style="plain" → send `plain_text` as-is.
        - style="ai" → strip HTML, ask the LLM to rewrite naturally while preserving
          every fact, send the result with parse_mode=None. Keyboard is preserved.
        - On any LLM failure (no key, timeout, empty response) → fall back to plain.
          Never raises.
        """
        from navig.gateway.channels.telegram_commands import get_command_style

        style = get_command_style(command, default=ai_default)

        if style != "ai":
            return await self.send_message(
                chat_id, plain_text,
                parse_mode=parse_mode,
                reply_to_message_id=reply_to_message_id,
                keyboard=keyboard,
            )

        import html as _html
        import re as _re

        clean = _re.sub(r"<[^>]+>", "", plain_text)
        clean = _html.unescape(clean).strip()
        if not clean:
            return await self.send_message(
                chat_id, plain_text,
                parse_mode=parse_mode,
                reply_to_message_id=reply_to_message_id,
                keyboard=keyboard,
            )

        system_prompt = (
            "You are NAVIG, speaking to the user in chat. Below is the raw output of "
            "a command. Rewrite it as a natural, conversational reply — concise, "
            "friendly, no bullet bloat. Preserve every fact (numbers, IDs, file paths, "
            "names, timestamps) EXACTLY. Use at most one emoji. Do NOT add fabricated "
            "detail. If the input is already a single short sentence, you may return "
            "it unchanged. "
            # A rewrite that silently changes the language of a command's output is
            # a worse answer than the raw text it replaced.
            + _command_output_language_directive()
        )
        if ai_hint:
            system_prompt += f" Hint: {ai_hint}"

        try:
            import asyncio as _asyncio

            from navig.llm.generate import run_llm

            # run_llm is SYNC — never call it directly on the gateway event loop
            # (it blocks the whole daemon for the full LLM round-trip). Offload it.
            result = await _asyncio.to_thread(
                run_llm,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": clean},
                ],
                mode="summary",
                effort="low",
            )
            rewritten = (getattr(result, "content", "") or "").strip()
            if rewritten:
                return await self.send_message(
                    chat_id, rewritten,
                    parse_mode=None,
                    reply_to_message_id=reply_to_message_id,
                    keyboard=keyboard,
                )
        except Exception as exc:
            logger.debug("AI rewrite failed for /%s (non-fatal): %s", command, exc)

        return await self.send_message(
            chat_id, plain_text,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            keyboard=keyboard,
        )

    async def send_message(
        self,
        chat_id: int,
        text: str,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
        keyboard: list[list[dict]] | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Send a message to a chat.

        ``business_connection_id`` posts ON BEHALF OF a Telegram Business
        connection (i.e. as the business account). Without it a send into a
        business chat is rejected — Telegram treats it as the bot DMing a user
        who never started it ("Forbidden: bot can't initiate conversation").
        """
        if parse_mode == "HTML":
            text = self._auto_markdown_to_html(text)

        # Proactive length guard — never hand Telegram an over-length body. The
        # classic sendMessage limit is 4096 UTF-16 units; long document-grade
        # replies belong on send_rich_message (32k + native "Show More") instead.
        try:
            from navig.gateway.channels.base import utf16_len
            from navig.gateway.channels.telegram_html import MAX_MESSAGE_UTF16

            if utf16_len(text) > MAX_MESSAGE_UTF16:
                return await self._send_long(
                    chat_id, text, parse_mode,
                    reply_to_message_id=reply_to_message_id, keyboard=keyboard,
                    business_connection_id=business_connection_id,
                )
        except Exception:  # noqa: BLE001 — the length guard must never block a send
            pass

        # Duplicate-delivery guard: an identical LONG outbound message to the same chat
        # inside a short window is a retry, a loop, or a foreign test sender — not a new
        # event (2026-10-22: 12 identical "Brief" sends inside 24 minutes). Short replies
        # and anything answering a specific message are exempt: those repeat on purpose.
        if not reply_to_message_id and not business_connection_id and len(text) >= 120:
            try:
                import hashlib

                from navig.notify.dedupe import claim

                fingerprint = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]
                if not claim(f"sendmsg:{chat_id}:{fingerprint}", 300.0):
                    logger.info("duplicate outbound message withheld for chat %s", chat_id)
                    return None
            except Exception:  # noqa: BLE001 — the guard must never block a send
                logger.debug("outbound duplicate guard skipped", exc_info=True)

        data = {
            "chat_id": chat_id,
            "text": text,
        }
        if parse_mode:
            data["parse_mode"] = parse_mode

        if reply_to_message_id:
            data["reply_to_message_id"] = reply_to_message_id

        if keyboard:
            data["reply_markup"] = self._reply_markup(keyboard)

        if business_connection_id:
            data["business_connection_id"] = business_connection_id

        result = await self._api_call("sendMessage", data)
        if result is None and parse_mode and _should_retry_without_markup():
            retry_data = {k: v for k, v in data.items() if k != "parse_mode"}
            result = await self._api_call("sendMessage", retry_data)
        return result

    @staticmethod
    def _reply_markup(keyboard: Any) -> dict:
        """Normalize a ``keyboard=`` value into a Telegram ``reply_markup`` dict.

        The house contract is that ``keyboard`` is a BARE list-of-rows
        (``list[list[dict]]``), which becomes ``{"inline_keyboard": rows}``. As a
        guard against the double-wrap footgun — a caller handing an already-built
        ``{"inline_keyboard": ...}`` markup dict, which used to yield
        ``inline_keyboard: {"inline_keyboard": ...}`` → Telegram 400 *field
        "inline_keyboard" must be of type Array* and a stuck "Thinking…" bubble —
        an existing markup dict is passed through unchanged instead of re-wrapped.
        """
        return keyboard if isinstance(keyboard, dict) else {"inline_keyboard": keyboard}

    async def _send_long(
        self,
        chat_id: int,
        text: str,
        parse_mode: str | None,
        *,
        reply_to_message_id: int | None = None,
        keyboard: list[list[dict]] | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Split an over-length body into ordered messages and send them.

        HTML bodies split tag-safely (no half-open ``<pre>``/``<blockquote>`` across
        a boundary); other bodies split newline-aligned. The reply anchor rides the
        first part, the keyboard the last. ``text`` is already parse-mode-rendered —
        this does not re-convert it.

        Returns the LAST part's result on full delivery, ``None`` when the first part is
        rejected (nothing went out), or a falsy :class:`PartialDelivery` when a later
        part is rejected after a prefix went out. It used to return ``last`` unconditionally, which decided the whole
        send from the final part alone — the same defect ``_send_with_attachments``
        documents, at the other end of the list:

        * earlier parts rejected but the last one lands -> a truthy result, so the
          caller reports success while the user reads a reply with a hole in it;
        * the last part rejected after the others went out -> ``None``, so a caller
          that retries sends the earlier parts AGAIN.

        Sending stops at the first rejection rather than continuing, so the reader gets
        a short **prefix** — visibly cut off — instead of text that looks complete but
        is missing its middle. `_api_call` has already exhausted its own 429 retry
        budget by the time it returns None, so this is a persistent failure, not a blip.
        """
        from navig.gateway.channels.base import utf16_safe_split
        from navig.gateway.channels.telegram_html import (
            MAX_MESSAGE_UTF16,
            split_html_for_telegram,
        )

        if parse_mode == "HTML":
            parts = split_html_for_telegram(text, max_utf16=MAX_MESSAGE_UTF16)
        else:
            parts = utf16_safe_split(text, max_utf16=MAX_MESSAGE_UTF16)
        if not parts:
            return None

        last: dict | None = None
        for i, part in enumerate(parts):
            is_first = i == 0
            is_last = i == len(parts) - 1
            data: dict = {"chat_id": chat_id, "text": part}
            if parse_mode:
                data["parse_mode"] = parse_mode
            if is_first and reply_to_message_id:
                data["reply_to_message_id"] = reply_to_message_id
            if is_last and keyboard:
                data["reply_markup"] = self._reply_markup(keyboard)
            if business_connection_id:
                # Every part posts as the business account — a split transcript
                # whose middle arrived as the BOT would be a different sender.
                data["business_connection_id"] = business_connection_id
            res = await self._api_call("sendMessage", data)
            if res is None and parse_mode and _should_retry_without_markup():
                retry ={k: v for k, v in data.items() if k != "parse_mode"}
                res = await self._api_call("sendMessage", retry)
            if res is None:
                logger.error(
                    "Telegram: long reply TRUNCATED — part %d of %d was rejected "
                    "(API retry budget exhausted); %d part(s) already delivered. "
                    "Stopping here so the reply is a short prefix rather than one "
                    "with a hole in the middle.",
                    i + 1,
                    len(parts),
                    i,
                )
                if i == 0:
                    return None
                # A prefix is on screen: distinct from "nothing sent", so a retrying
                # caller does not resend (and duplicate) the parts already delivered.
                partial = PartialDelivery(last or {})
                partial["delivered"] = i
                partial["total"] = len(parts)
                return partial
            last = res
        return last

    @staticmethod
    def _auto_markdown_to_html(text: str) -> str:
        """Convert Markdown-like text to HTML when no HTML tags are present.

        This prevents raw ``**bold**`` / ``_italic_`` markers from leaking to
        Telegram when upstream content is generated in Markdown.
        """
        src = str(text or "")
        if not src:
            return src

        # Keep explicit HTML payloads untouched.
        if re.search(r"<\s*/?\s*[a-zA-Z][^>]*>", src):
            return src

        markdownish = re.search(
            r"(\*\*|__|~~|`|^\s{0,3}#{1,6}\s|^\s*[-*+]\s|\[[^\]]+\]\([^)]+\)|(?<!\w)_[^_\n]+_(?!\w))",
            src,
            flags=re.MULTILINE,
        )
        if not markdownish:
            return src

        try:
            from navig.gateway.channels.telegram_html import md_to_html

            converted = md_to_html(src)
            return converted or src
        except Exception:
            return src

    async def send_typing(self, chat_id: int):
        """Send typing indicator."""
        await self._api_call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        parse_mode: str = "HTML",
        keyboard: list | None = None,
    ) -> dict | None:
        """Edit an existing message.

        Returns the edited message dict on success, or None on failure
        (including when Telegram rejects with "message is not modified").
        Routes through ``_api_call`` so rate-limit handling applies.
        """
        payload: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if keyboard is not None:
            payload["reply_markup"] = self._reply_markup(keyboard)

        result = await self._api_call("editMessageText", payload)
        if result is not None:
            return result
        if parse_mode and _should_retry_without_markup():
            # Retry without parse_mode for HTML parse errors ONLY — never for
            # "message is not modified", or an identical refresh rewrites the
            # card with its tags showing (see _is_entity_parse_error).
            retry_payload = {k: v for k, v in payload.items() if k != "parse_mode"}
            return await self._api_call("editMessageText", retry_payload)
        return None

    async def edit_rich_message(
        self,
        chat_id: int,
        message_id: int,
        *,
        html: str | None = None,
        markdown: str | None = None,
        fallback_html: str | None = None,
        keyboard: list | None = None,
    ) -> dict | None:
        """Edit a card in place and keep its rich body.

        ``editMessageText`` takes a ``rich_message`` (Bot API 10.1), so a card
        whose buttons re-render it does not have to fall back to a plain body and
        lose its headings, table and in-bubble buttons. ``fallback_html`` is the
        classic projection of the same card — used when the chat cannot render
        rich messages, and never derived from the rich body (``<h2>``/``<table>``
        would be rejected as unknown tags and the edit would fail outright).
        """
        allowed = (
            (html is not None or markdown is not None)
            and self._rich_messages_enabled()
            and getattr(self, "_rich_supported", None) is not False
        )
        if allowed:
            rich: dict = {"html": html} if html is not None else {"markdown": markdown or ""}
            payload: dict = {"chat_id": chat_id, "message_id": message_id, "rich_message": rich}
            # A body that draws its own <tg-button-row> buttons gets no keyboard:
            # the same rows twice on screen is a bug the reader sees immediately.
            if keyboard is not None and not _body_has_buttons(html):
                payload["reply_markup"] = self._reply_markup(keyboard)
            result = await self._api_call("editMessageText", payload)
            if result is not None:
                return result
        if fallback_html is not None:
            return await self.edit_message(chat_id, message_id, fallback_html, keyboard=keyboard)
        if html is not None:
            # A rich-only body is not retryable as classic HTML: the caller owns a
            # classic projection or this edit cannot happen at all.
            return None
        return await self.edit_message(
            chat_id, message_id, markdown or "", parse_mode="", keyboard=keyboard
        )

    async def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        keyboard: dict | None,
    ) -> dict | None:
        """Edit only the inline keyboard of a message without changing its text."""
        payload: dict = {
            "chat_id": chat_id,
            "message_id": message_id,
        }
        if keyboard is not None:
            payload["reply_markup"] = keyboard
        else:
            payload["reply_markup"] = {}
        return await self._api_call("editMessageReplyMarkup", payload)

    # -- Monitoring helpers -----------------------------------------------------

    @staticmethod
    def _mon_bar(pct: float, width: int = 14) -> str:
        """Delegate monitoring progress-bar helper to TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._mon_bar(pct, width=width)

    @staticmethod
    def _mon_status_icon(pct: float, high: int = 80, med: int = 60) -> str:
        """Delegate monitoring status-icon helper to TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._mon_status_icon(pct, high=high, med=med)

    @staticmethod
    def _mon_header(icon: str, title: str, subtitle: str = "") -> str:
        """Delegate monitoring header helper to TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._mon_header(icon, title, subtitle=subtitle)

    @staticmethod
    def _mon_host_ctx() -> tuple:
        """Delegate monitoring host-context helper to TelegramCommandsMixin."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        return TelegramCommandsMixin._mon_host_ctx()

    async def _send_monitor_card(
        self,
        chat_id: int,
        text_payload: str,
        keyboard: list[list[dict]],
        message_id: int | None = None,
    ) -> None:
        """Forwarding wrapper — delegate to TelegramCommandsMixin._send_monitor_card."""
        from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, text_payload, keyboard, message_id=message_id
        )

    @staticmethod
    def _strip_internal_tags(text: str) -> str:
        """Remove LLM internal reasoning tags from response text."""
        import re as _re

        # Strip reasoning model chain-of-thought tags (<think>, <thinking>, etc.)
        text = _re.sub(
            r"<(think|thinking|reasoning|thought)>.*?</(think|thinking|reasoning|thought)>",
            "",
            text,
            flags=_re.DOTALL | _re.IGNORECASE,
        )

        # Strip search-quality reflection/score and raw search tags
        text = _re.sub(
            r"<searchquality(?:reflection|score)[^>]*>.*?</searchquality(?:reflection|score)[^>]*>",
            "",
            text,
            flags=_re.DOTALL | _re.IGNORECASE,
        )
        text = _re.sub(
            r"<search>.*?</search>",
            "",
            text,
            flags=_re.DOTALL | _re.IGNORECASE,
        )
        # Collapse multiple blank lines introduced by removal
        text = _re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    @staticmethod
    def _normalize_md(text: str) -> str:
        """Convert standard Markdown to Telegram Markdown V1 compatible format.

        Delegates to ``MarkdownFormatter`` (telegram_formatter module) which
        handles headings → Unicode symbol decorations, **bold** → *bold*,
        bullet/numbered lists, blockquotes, and code-block passthrough.

        Falls back to a minimal inline conversion if the formatter module is
        unavailable, so this method is always safe to call.
        """
        try:
            from navig.gateway.channels.telegram_formatter import (
                FormatterPrefs,
                MarkdownFormatter,
            )

            return MarkdownFormatter().convert(text, FormatterPrefs())
        except Exception:
            # Minimal fallback: just convert **bold** → *bold* and headings
            import re as _re

            text = _re.sub(r"\*\*(.+?)\*\*", r"*\1*", text, flags=_re.DOTALL)
            text = _re.sub(r"^#{1,6}[ \t]+(.+)$", r"*\1*", text, flags=_re.MULTILINE)
            return text

    async def _send_html_with_fallback(
        self,
        chat_id: int,
        text: str,
        keyboard: dict | None = None,
    ) -> dict | None:
        """Send *text* with HTML formatting.

        ``send_message`` already contains parse-mode fallback logic (HTML -> plain),
        so this helper intentionally performs a single call to avoid duplicate retries.
        Returns the Telegram message dict (contains ``message_id``) or ``None``.
        """
        return await self.send_message(chat_id, text, parse_mode="HTML", keyboard=keyboard)

    async def _send_md_with_fallback(
        self,
        chat_id: int,
        text: str,
        keyboard: dict | None = None,
    ) -> None:
        """Deprecated: use ``_send_html_with_fallback`` instead."""
        await self._send_html_with_fallback(chat_id, text, keyboard=keyboard)

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        """Delete a message."""
        result = await self._api_call(
            "deleteMessage",
            {
                "chat_id": chat_id,
                "message_id": message_id,
            },
        )
        return result is not None

    async def send_voice(
        self,
        chat_id: int,
        audio_data: bytes,
        reply_to_message_id: int | None = None,
    ) -> dict | None:
        """Send a spoken reply as a Telegram voice note, with an audio-file fallback.

        Tries ``sendVoice`` (the round voice-note bubble). If that's rejected —
        e.g. the recipient's "Voice Messages" privacy restriction
        (``VOICE_MESSAGES_FORBIDDEN``), or because the codec isn't OGG/OPUS (our
        TTS providers emit MP3) — it falls back to ``sendAudio``, which accepts
        MP3 and is NOT subject to the voice-message privacy setting. Either way
        the user hears the reply.
        """
        if not self._session or not aiohttp:
            return None

        # 1) Preferred: a true voice note (OGG/OPUS round bubble).
        try:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            form.add_field("voice", audio_data, filename="voice.ogg", content_type="audio/ogg")
            self._add_reply_fields(form, reply_to_message_id)
            async with self._session.post(f"{self.base_url}/sendVoice", data=form) as resp:
                result = await resp.json()
                if result.get("ok"):
                    _tidy_note(result.get("result"))
                    return result.get("result")
                desc = str(result.get("description", ""))
                # Privacy block or codec mismatch → deliver as a normal audio clip.
                logger.info("sendVoice rejected (%s) — falling back to sendAudio", desc)
        except Exception as e:  # noqa: BLE001
            logger.info("sendVoice failed (%s) — falling back to sendAudio", e)

        # 2) Fallback: a normal audio file (plays inline; accepts mp3/m4a/etc.).
        try:
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            form.add_field("audio", audio_data, filename="reply.mp3", content_type="audio/mpeg")
            self._add_reply_fields(form, reply_to_message_id)
            async with self._session.post(f"{self.base_url}/sendAudio", data=form) as resp:
                result = await resp.json()
                if result.get("ok"):
                    _tidy_note(result.get("result"))
                    return result.get("result")
                logger.warning("sendAudio fallback error: %s", result.get("description"))
                return None
        except Exception as e:  # noqa: BLE001
            logger.warning("send_voice fallback failed: %s", e)
            return None

    @staticmethod
    def _caption_to_html(caption: str) -> str:
        """Render a media caption for ``parse_mode=HTML``.

        Captions the caller already built as HTML pass through untouched; anything
        else is rendered markdown→HTML (which ALSO escapes bare ``&``/``<``/``>``),
        so a plain caption — a URL with a query string, "Tips & Tricks" — is valid
        HTML and never trips Telegram's parser, while ``**bold**`` / links / code
        render just like they do in text messages.
        """
        if re.search(r"<\s*/?\s*[a-zA-Z][^>]*>", caption):
            return caption
        try:
            from navig.gateway.channels.telegram_html import md_to_html

            return md_to_html(caption) or caption
        except Exception:  # noqa: BLE001 — a caption must never break the upload
            return caption

    @staticmethod
    def _is_caption_parse_error(desc: str) -> bool:
        """True when a Bot API error description looks like an HTML-parse failure."""
        d = (desc or "").lower()
        return "parse" in d or "entit" in d or "tag" in d

    @staticmethod
    def _add_reply_fields(form: Any, reply_to_message_id: int | None) -> None:
        """Add reply-threading fields to a multipart media form.

        Includes ``allow_sending_without_reply`` so a media upload still lands when
        the threaded message is gone (deleted, or not repliable in a business chat)
        instead of failing with ``400 message to be replied not found``. Multipart
        media sends post directly and bypass ``_api_call``'s reply-to backstop, so
        they need the flag inline — the same degradation ``send_rich_message`` gets.

        It also applies the forum thread for the same reason: ``_api_call`` is the
        injection point for ``_FORUM_THREAD``, and these direct posts never reach it.
        """
        thread = _FORUM_THREAD.get()
        if thread is not None:
            form.add_field("message_thread_id", str(thread))
        if not reply_to_message_id:
            return
        form.add_field("reply_to_message_id", str(reply_to_message_id))
        form.add_field("allow_sending_without_reply", "true")

    async def _post_media(
        self,
        method: str,
        chat_id: int,
        media_field: str,
        media_bytes: bytes,
        *,
        filename: str,
        content_type: str,
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
        extra_fields: dict[str, str] | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Upload media via a multipart Bot API call (sendPhoto/Video/Document/…).

        Shared by every media sender so caption handling is uniform:
        * when ``parse_mode == "HTML"`` the caption is rendered like a text message
          (markdown → HTML, with special characters escaped);
        * a caption that STILL trips Telegram's HTML parser is resent once WITHOUT
          ``parse_mode`` so the media goes out with a plain caption instead of being
          silently dropped — the previous behaviour returned ``None`` and lost the
          whole upload on any caption parse error.

        ``business_connection_id`` posts the media ON BEHALF OF a business
        connection (as the business account) — the one route Telegram accepts
        for a business chat; without it the upload is rejected like any other
        message to a user who never started the bot.
        """
        if not self._session or not aiohttp:
            return None
        if caption and parse_mode == "HTML":
            caption = self._caption_to_html(caption)
            # Telegram caps media captions at 1024 UTF-16 units. Rendering markdown
            # can push a near-limit caption over, and "caption too long" is NOT a
            # parse error (no retry) — so keep it in-bounds tag-safely.
            from navig.gateway.channels.base import utf16_len

            if utf16_len(caption) > 1024:
                from navig.gateway.channels.telegram_html import split_html_for_telegram

                parts = split_html_for_telegram(caption, max_utf16=1024)
                caption = parts[0] if parts else caption

        def _build(pm: str | None):
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            form.add_field(media_field, media_bytes, filename=filename, content_type=content_type)
            if caption:
                form.add_field("caption", caption)
            if pm:
                form.add_field("parse_mode", pm)
            if business_connection_id:
                form.add_field("business_connection_id", business_connection_id)
            for key, value in (extra_fields or {}).items():
                form.add_field(key, value)
            self._add_reply_fields(form, reply_to_message_id)
            return form

        url = f"{self.base_url}/{method}"
        try:
            async with self._session.post(url, data=_build(parse_mode)) as resp:
                result = await resp.json()
            if result.get("ok"):
                _tidy_note(result.get("result"))
                return result.get("result")
            desc = result.get("description") or ""
            if caption and parse_mode and self._is_caption_parse_error(desc):
                # Rebuild the form (aiohttp FormData is single-use) without the
                # parse mode and resend, so the media still lands.
                async with self._session.post(url, data=_build(None)) as resp2:
                    result = await resp2.json()
                if result.get("ok"):
                    _tidy_note(result.get("result"))
                    return result.get("result")
                desc = result.get("description") or desc
            logger.warning("%s API error: %s", method, desc)
            return None
        except Exception as e:  # noqa: BLE001
            logger.warning("%s failed: %s", method, e)
            return None

    async def send_photo(
        self,
        chat_id: int,
        photo_data: bytes,
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Send a photo message to a chat (caption rendered as HTML)."""
        return await self._post_media(
            "sendPhoto", chat_id, "photo", photo_data,
            filename="image.jpeg", content_type="image/jpeg",
            caption=caption, parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            business_connection_id=business_connection_id,
        )

    async def send_media_group(
        self,
        chat_id: int,
        photos: list[bytes],
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
        business_connection_id: str | None = None,
    ) -> list[dict] | None:
        """Send several photos as ONE album (sendMediaGroup Bot API).

        A slideshow arriving as N separate messages buries the chat and loses the
        fact that the images are one post; an album is a single scrollable gallery.

        The caption rides the FIRST item, which is where Telegram shows an album's
        caption. Same contract as :meth:`_post_media`: a caption that trips the HTML
        parser is resent once without ``parse_mode`` rather than losing the upload,
        and a rejected send returns ``None`` instead of raising, so callers can tell
        "did not land" from "landed".

        Telegram accepts 2–10 items. A single photo is NOT a valid group, so the
        caller keeps using :meth:`send_photo` for that; passing 1 here returns None
        rather than silently sending nothing.
        """
        if not self._session or not aiohttp:
            return None
        if not 2 <= len(photos) <= 10:
            logger.debug("send_media_group needs 2..10 photos, got %d", len(photos))
            return None
        if caption and parse_mode == "HTML":
            caption = self._caption_to_html(caption)
            from navig.gateway.channels.base import utf16_len

            if utf16_len(caption) > 1024:
                from navig.gateway.channels.telegram_html import split_html_for_telegram

                parts = split_html_for_telegram(caption, max_utf16=1024)
                caption = parts[0] if parts else caption

        import json  # noqa: PLC0415 — lazy, like every other import in this module

        def _build(pm: str | None):
            form = aiohttp.FormData()
            form.add_field("chat_id", str(chat_id))
            media: list[dict[str, Any]] = []
            for i, data in enumerate(photos):
                key = f"file{i}"
                item: dict[str, Any] = {"type": "photo", "media": f"attach://{key}"}
                if i == 0 and caption:
                    item["caption"] = caption
                    if pm:
                        item["parse_mode"] = pm
                media.append(item)
                form.add_field(key, data, filename=f"{i:02d}.jpg", content_type="image/jpeg")
            form.add_field("media", json.dumps(media))
            if business_connection_id:
                form.add_field("business_connection_id", business_connection_id)
            self._add_reply_fields(form, reply_to_message_id)
            return form

        url = f"{self.base_url}/sendMediaGroup"
        try:
            async with self._session.post(url, data=_build(parse_mode)) as resp:
                result = await resp.json()
            if result.get("ok"):
                _tidy_note(result.get("result"))
                return result.get("result")
            desc = result.get("description") or ""
            if caption and parse_mode and self._is_caption_parse_error(desc):
                async with self._session.post(url, data=_build(None)) as resp2:
                    result = await resp2.json()
                if result.get("ok"):
                    _tidy_note(result.get("result"))
                    return result.get("result")
                desc = result.get("description") or desc
            logger.warning("sendMediaGroup API error: %s", desc)
            return None
        except Exception as e:  # noqa: BLE001
            logger.warning("sendMediaGroup failed: %s", e)
            return None

    async def send_document(
        self,
        chat_id: int,
        document_data: bytes,
        filename: str = "file",
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Send a document/file to a chat (sendDocument Bot API)."""
        return await self._post_media(
            "sendDocument", chat_id, "document", document_data,
            filename=filename, content_type="application/octet-stream",
            caption=caption, parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            business_connection_id=business_connection_id,
        )

    async def send_audio(
        self,
        chat_id: int,
        audio_data: bytes,
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        filename: str = "audio.m4a",
        title: str | None = None,
        performer: str | None = None,
        duration: int | None = None,
        reply_to_message_id: int | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Send an audio track to a chat (sendAudio Bot API).

        Distinct from ``send_voice`` (a voice note, which Telegram requires to be
        OGG/Opus) and from ``send_document`` (an inert attachment): sendAudio
        renders an in-chat player with title/performer, which is what an extracted
        soundtrack should be.
        """
        extra: dict[str, str] = {}
        if title:
            extra["title"] = title
        if performer:
            extra["performer"] = performer
        if duration is not None:
            extra["duration"] = str(duration)
        # Label the bytes as what they are: the default filename is an .m4a, and
        # calling every upload audio/mpeg mislabels the AAC track it usually is.
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        content_type = _AUDIO_CONTENT_TYPES.get(ext, "audio/mpeg")
        return await self._post_media(
            "sendAudio", chat_id, "audio", audio_data,
            filename=filename, content_type=content_type,
            caption=caption, parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            extra_fields=extra or None,
            business_connection_id=business_connection_id,
        )

    async def send_video(
        self,
        chat_id: int,
        video_data: bytes,
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        duration: int | None = None,
        width: int | None = None,
        height: int | None = None,
        reply_to_message_id: int | None = None,
        supports_streaming: bool | None = None,
        business_connection_id: str | None = None,
    ) -> dict | None:
        """Send a video to a chat (sendVideo Bot API).

        ``supports_streaming=True`` marks the upload suitable for in-flight
        playback (Telegram then streams instead of buffering; SCHEMA's legacy
        poster always set it for episode MP4s). ``None`` omits the field — the
        pre-existing wire behaviour, so existing callers are byte-identical.
        """
        extra: dict[str, str] = {}
        if duration is not None:
            extra["duration"] = str(duration)
        if width is not None:
            extra["width"] = str(width)
        if height is not None:
            extra["height"] = str(height)
        if supports_streaming is not None:
            extra["supports_streaming"] = "true" if supports_streaming else "false"
        return await self._post_media(
            "sendVideo", chat_id, "video", video_data,
            filename="video.mp4", content_type="video/mp4",
            caption=caption, parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
            extra_fields=extra or None,
            business_connection_id=business_connection_id,
        )

    # ── Rich messages (sendRichMessage / sendRichMessageDraft) ───────────────
    # Telegram's rich-message API renders full markdown/HTML: headings, tables,
    # block quotes, collapsible <details>, footnotes, formulas, media collages.
    # It is brand-new and may not be enabled on every Bot API server/account yet,
    # so these methods degrade gracefully — the first "method not found"-style
    # failure flips _rich_supported = False and every call routes through the
    # normal HTML send_message thereafter (no per-message latency hit).

    def _rich_messages_enabled(self) -> bool:
        try:
            from navig.core import Config
            from navig.core.coerce import coerce_bool

            # Same raw-string trap as telegram.stream_replies: the documented
            # `navig config set telegram.rich_messages false` was a no-op.
            return coerce_bool(Config().get("telegram.rich_messages", True), default=True)
        except Exception:  # noqa: BLE001
            return True

    async def send_rich_message(
        self,
        chat_id: int,
        *,
        markdown: str | None = None,
        html: str | None = None,
        fallback_html: str | None = None,
        business_connection_id: str | None = None,
        reply_to_message_id: int | None = None,
        keyboard: list[list[dict]] | None = None,
        is_rtl: bool = False,
        skip_entity_detection: bool = False,
        keyboard_in_body: bool = False,
    ) -> dict | None:
        """Send a rich formatted message (``sendRichMessage``). Pass EITHER
        ``markdown`` (preferred — our AI outputs are already markdown) or ``html``.

        Falls back to a basic-HTML ``send_message`` when rich messages aren't
        available (learned + cached on this channel instance). ``fallback_html``
        is the body that fallback sends when the caller already owns a classic
        projection of the same content (:mod:`navig.telegram.card_doc`): rich-only
        tags such as ``<h1>``/``<ul>``/``<table>`` cannot be retried as classic
        HTML, so reusing them would turn a layout downgrade into a lost message.

        ``keyboard_in_body`` says the rich HTML already carries its buttons as
        ``<tg-button-row>`` blocks (:meth:`navig.telegram.card_doc.Card.rich_html`):
        the rich send then omits ``reply_markup`` so the same buttons are not
        drawn twice, while the classic fallback still gets ``keyboard`` because
        ``sendMessage`` has no in-body buttons and would show none at all.
        """
        if not self._session or (not markdown and not html):
            return None
        if not self._rich_messages_enabled() or getattr(self, "_rich_supported", None) is False:
            return await self._rich_fallback(
                chat_id, markdown, html,
                business_connection_id=business_connection_id,
                reply_to_message_id=reply_to_message_id, keyboard=keyboard,
                fallback_html=fallback_html,
            )
        rich: dict = {"html": html} if html is not None else {"markdown": markdown}
        if is_rtl:
            rich["is_rtl"] = True
        if skip_entity_detection:
            rich["skip_entity_detection"] = True
        data: dict = {"chat_id": chat_id, "rich_message": rich}
        if business_connection_id:
            data["business_connection_id"] = business_connection_id
        # Posts directly, bypassing _api_call's forum injection — apply it here.
        thread = _FORUM_THREAD.get()
        if thread is not None:
            data["message_thread_id"] = thread
        if reply_to_message_id:
            # allow_sending_without_reply: if the threaded message is gone (deleted,
            # or not repliable in a business chat) send it anyway instead of 400ing.
            # sendRichMessage posts directly, bypassing _api_call's reply-to backstop.
            data["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        if keyboard and not (keyboard_in_body or _body_has_buttons(html)):
            data["reply_markup"] = self._reply_markup(keyboard)
        try:
            async with self._session.post(f"{self.base_url}/sendRichMessage", json=data) as resp:
                result = await resp.json()
            if result.get("ok"):
                self._rich_supported = True
                _tidy_note(result.get("result"))
                return result.get("result")
            desc = (result.get("description") or "").lower()
            if (resp.status == 404 or "not found" in desc or "unknown method" in desc
                    or "not supported" in desc or "rich message" in desc
                    or "can't send rich" in desc):
                self._rich_supported = False
                logger.info("sendRichMessage unsupported here — using HTML messages (%s).", desc[:80])
            else:
                logger.debug("sendRichMessage error, falling back: %s", desc[:120])
        except Exception as exc:  # noqa: BLE001
            logger.debug("sendRichMessage failed, falling back: %s", exc)
        return await self._rich_fallback(
            chat_id, markdown, html,
            business_connection_id=business_connection_id,
            reply_to_message_id=reply_to_message_id, keyboard=keyboard,
            fallback_html=fallback_html,
        )

    async def _rich_fallback(
        self, chat_id, markdown, html, *, business_connection_id,
        reply_to_message_id, keyboard, fallback_html: str | None = None,
    ) -> dict | None:
        """Render a rich message down to a basic-HTML send (or a business send).

        ``fallback_html`` wins over ``html``: a caller that owns its own classic
        body (:mod:`navig.telegram.card_doc`) hands over something ``sendMessage``
        can parse, instead of rich-only block tags it would reject outright.
        """
        if fallback_html is not None:
            text, parse = fallback_html, "HTML"
        elif html is not None:
            text, parse = html, "HTML"
        else:
            try:
                text = self._md_to_html(markdown or "")
            except Exception:  # noqa: BLE001
                text = markdown or ""
            parse = "HTML"
        if business_connection_id:
            data: dict = {
                "chat_id": chat_id, "text": text, "parse_mode": parse,
                "business_connection_id": business_connection_id,
            }
            if reply_to_message_id:
                data["reply_to_message_id"] = reply_to_message_id
            if keyboard:
                data["reply_markup"] = self._reply_markup(keyboard)
            return await self._api_call("sendMessage", data)
        return await self.send_message(
            chat_id, text, parse_mode=parse,
            reply_to_message_id=reply_to_message_id, keyboard=keyboard,
        )

    async def send_rich_message_draft(
        self, chat_id: int, draft_id: int, *, markdown: str | None = None,
        html: str | None = None, is_rtl: bool = False,
    ) -> bool:
        """Stream a partial rich message (ephemeral ~30s preview) via
        ``sendRichMessageDraft`` — use a ``<tg-thinking>`` block while generating,
        then call ``send_rich_message`` to persist the final. No-op where rich
        messages aren't supported."""
        if not self._session or (not markdown and not html):
            return False
        if not self._rich_messages_enabled() or getattr(self, "_rich_supported", None) is False:
            return False
        rich: dict = {"html": html} if html is not None else {"markdown": markdown}
        if is_rtl:
            rich["is_rtl"] = True
        data = {"chat_id": chat_id, "draft_id": int(draft_id), "rich_message": rich}
        try:
            async with self._session.post(f"{self.base_url}/sendRichMessageDraft", json=data) as resp:
                result = await resp.json()
            return bool(result.get("ok"))
        except Exception:  # noqa: BLE001
            return False

    async def send_animation(
        self,
        chat_id: int,
        animation_data: bytes,
        caption: str | None = None,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
    ) -> dict | None:
        """Send an animation (GIF or H.264/MPEG-4 AVC) to a chat (sendAnimation Bot API)."""
        return await self._post_media(
            "sendAnimation", chat_id, "animation", animation_data,
            filename="animation.gif", content_type="image/gif",
            caption=caption, parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
        )

    async def send_sticker(
        self,
        chat_id: int,
        sticker: str,
        reply_to_message_id: int | None = None,
    ) -> dict | None:
        """Send a sticker to a chat.  *sticker* is a file_id or URL (sendSticker Bot API)."""
        data: dict = {"chat_id": chat_id, "sticker": sticker}
        if reply_to_message_id:
            data["reply_to_message_id"] = reply_to_message_id
        return await self._api_call("sendSticker", data)

    async def send_poll(
        self,
        chat_id: int,
        question: str,
        options: list[str],
        *,
        is_anonymous: bool = True,
        poll_type: str = "regular",
        allows_multiple_answers: bool = False,
        correct_option_id: int | None = None,
        explanation: str | None = None,
        explanation_parse_mode: str | None = "HTML",
        is_closed: bool = False,
        reply_to_message_id: int | None = None,
    ) -> dict | None:
        """Send a native Telegram poll (sendPoll Bot API)."""
        import json as _json

        data: dict = {
            "chat_id": chat_id,
            "question": question,
            "options": _json.dumps(options),
            "is_anonymous": is_anonymous,
            "type": poll_type,
            "allows_multiple_answers": allows_multiple_answers,
            "is_closed": is_closed,
        }
        if correct_option_id is not None:
            data["correct_option_id"] = correct_option_id
        if explanation:
            data["explanation"] = explanation
            if explanation_parse_mode:
                data["explanation_parse_mode"] = explanation_parse_mode
        if reply_to_message_id:
            data["reply_to_message_id"] = reply_to_message_id
        return await self._api_call("sendPoll", data)

    async def pin_message(
        self,
        chat_id: int,
        message_id: int,
        disable_notification: bool = False,
    ) -> bool:
        """Pin a message in a chat (pinChatMessage Bot API).  Returns True on success."""
        result = await self._api_call(
            "pinChatMessage",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "disable_notification": disable_notification,
            },
        )
        return result is not None

    async def set_reaction(
        self,
        chat_id: int,
        message_id: int,
        emoji: str = "👍",
        is_big: bool = False,
    ) -> bool:
        """Set a reaction emoji on a message (setMessageReaction Bot API).

        Available from Bot API 7.0.  Falls back gracefully on older API versions.
        Returns True if the reaction was accepted.
        """
        result = await self._api_call(
            "setMessageReaction",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": emoji}],
                "is_big": is_big,
            },
        )
        return result is not None


def create_telegram_channel(gateway, config: dict[str, Any]) -> TelegramChannel | None:
    """
    Create a Telegram channel from config.

    Config structure:
    {
        "bot_token": "123456:ABC-DEF...",
        "allowed_users": [12345, 67890],
        "allowed_groups": [-123456789]
    }
    """
    bot_token = config.get("bot_token")
    if not bot_token:
        logger.error("Telegram bot_token not configured")
        return None

    async def handle_message(channel, user_id, message, metadata, on_partial=None):
        """Route message through gateway (``on_partial`` streams the reply as it is written)."""
        return await gateway.router.route_message(
            channel=channel,
            user_id=user_id,
            message=message,
            metadata=metadata,
            on_partial=on_partial,
        )

    async def handle_approval_response(
        user_id: int,
        approved: bool,
        request_id: str | None = None,
    ) -> tuple[bool, str]:
        manager = getattr(gateway, "approval_manager", None)
        if not manager:
            return False, _tr("tg.mainx.appr_unavail")

        resolved_id = (request_id or "").strip()
        if not resolved_id:
            pending: list[dict[str, Any]] = []
            try:
                if hasattr(manager, "get_pending"):
                    pending = (
                        manager.get_pending(
                            channel="telegram",
                            user_id=str(user_id),
                        )
                        or []
                    )
                elif hasattr(manager, "list_pending"):
                    for req in manager.list_pending() or []:
                        if getattr(req, "channel", "") != "telegram":
                            continue
                        if str(getattr(req, "user_id", "")) != str(user_id):
                            continue
                        pending.append({"id": getattr(req, "id", "")})
            except Exception:
                pending = []

            if len(pending) == 1:
                resolved_id = str(pending[0].get("id", "")).strip()
            elif len(pending) > 1:
                return False, _tr("tg.mainx.appr_multiple")
            else:
                return False, _tr("tg.mainx.appr_none")

        # AUDIT DECISION:
        # Is this the correct implementation? Yes — request ownership and channel are
        # checked before responding to the approval manager.
        # Does it break any existing callers? No — callback behavior is additive and
        # falls back gracefully when approval manager is unavailable.
        # Is there a simpler alternative? Yes, but skipping ownership checks weakens security.
        if hasattr(manager, "get_request"):
            request = manager.get_request(resolved_id)
            if request:
                request_user = str(request.get("user_id", ""))
                request_channel = str(request.get("channel", ""))
                if request_user and request_user != str(user_id):
                    return False, _tr("tg.mainx.appr_other_user")
                if request_channel and request_channel != "telegram":
                    return False, _tr("tg.mainx.appr_channel")

        try:
            success = await manager.respond(request_id=resolved_id, approved=approved)
        except TypeError:
            # Compatibility for older test doubles that use positional args.
            success = await manager.respond(resolved_id, approved)

        if not success:
            return False, _tr("tg.mainx.appr_expired")

        verdict = _tr("tg.mainx.appr_approved" if approved else "tg.mainx.appr_denied")
        return True, f"{verdict} ({resolved_id})"


    channel = TelegramChannel(
        bot_token=bot_token,
        allowed_users=config.get("allowed_users"),
        allowed_groups=config.get("allowed_groups"),
        on_message=handle_message,
        on_approval_response=handle_approval_response,
        require_auth=require_auth_enabled(config.get("require_auth", True)),
    )
    # The gateway was only ever captured in the `handle_message` closure above, so the
    # channel itself could not reach it. `_refresh_ai_runtime_after_router_update` needs it:
    # after a provider/model switch it flushes the cached ConversationalAgent, and its
    # documented fallback for "self is not a ChannelRouter subclass" is exactly
    # `getattr(self, "gateway", None)` -- which was always None here, so the flush silently
    # did nothing and the next message kept answering through the OLD provider.
    channel.gateway = gateway
    return channel




# ── commands-mixin methods the callback layer reaches through the channel ─────────────────
#
# `CallbackHandler` is built as `CallbackHandler(self)`, so its `self.channel` IS this class.
# It calls eight private handlers that live on TelegramCommandsMixin -- and this class does
# NOT inherit that mixin (runtime MRO is TelegramChannel then object; the inheritance shown in
# the module docstrings is TYPE_CHECKING prose). Command dispatch works because it builds
# `functools.partial(mixin_fn, self)` at call time, which puts nothing on the instance, so
# `self.channel._handle_providers(...)` was an AttributeError the moment a button was pressed:
# the AI provider and models menus, the voice/audio menus, and the API-key paste flow.
#
# Bound explicitly from a NAMED list rather than a `__getattr__` fallback. A fallback would
# make every typo resolve silently and would defeat
# tests/gateway/test_telegram_channel_calls_resolve.py, which exists to catch exactly this.
#
# The two trailing entries are not called from the callback layer directly -- they are what
# `_handle_models_command` and `_handle_voice_menu` reach for internally, and inside a mixin
# method `self._sibling()` also resolves HERE. Binding the entry point without them just moves
# the AttributeError one frame deeper.
from navig.gateway.channels.telegram_api import (  # noqa: E402 - after the class by necessity
    TelegramApiMixin as _TelegramApiMixin,
)
from navig.gateway.channels.telegram_autoheal import (  # noqa: E402 - after the class by necessity
    AutoHealMixin as _AutoHealMixin,
)
from navig.gateway.channels.telegram_commands import (  # noqa: E402 - after the class by necessity
    TelegramCommandsMixin as _TelegramCommandsMixin,
)
from navig.gateway.channels.telegram_features import (  # noqa: E402 - after the class by necessity
    TelegramFeaturesMixin as _TelegramFeaturesMixin,
)
from navig.gateway.channels.telegram_mesh import (  # noqa: E402 - after the class by necessity
    TelegramMeshMixin as _TelegramMeshMixin,
)
from navig.gateway.channels.telegram_messaging_mixin import (  # noqa: E402 - after the class by necessity
    TelegramMessagingMixin as _TelegramMessagingMixin,
)
from navig.gateway.channels.telegram_voice import (  # noqa: E402 - after the class by necessity
    TelegramVoiceMixin as _TelegramVoiceMixin,
)

_CALLBACK_REACHABLE_COMMAND_METHODS = (
    "_deactivate_provider",
    "_handle_models_command",
    "_handle_provider_hybrid",
    "_handle_provider_reset",
    "_handle_provider_show",
    "_handle_provider_vision",
    "_handle_providers",
    "_handle_voice_menu",
    "_handle_audio_menu",     # reached by _handle_voice_menu
    "_handle_tier_command",   # reached by _handle_models_command
    # Reached through `getattr(self.channel, "<name>", None)` rather than an attribute
    # access, so the callback layer degrades SILENTLY when they are missing instead of
    # raising -- which is strictly worse to diagnose:
    "_handle_kill_confirm_callback",  # the kill-confirm button answered "Killing…" and
                                      # then fell through `if handler:` and returned,
                                      # so nothing was ever killed
    "_handle_ai_command",             # the /ai panel never re-rendered after a tier pick,
                                      # so the choice looked like it had not registered
    # The settings-menu navigation table (`_NAV` in telegram_keyboards.py) maps a callback to a
    # method NAME and resolves it with `getattr(self.channel, method_name, None)`. A variable
    # name, so no static scan can follow it -- and the same `if method:` fallthrough, after
    # `self._answer(cb_id, "")` has already dismissed the spinner. These four are live, rendered
    # buttons that did nothing at all:
    "_handle_settings_hub",           # "⚙️ All settings"
    "_handle_providers_and_models",   # "🤖 Providers & Models"
    "_handle_provider_voice",         # "🎤 Voice API Keys"
    "_handle_mode",                   # "🎯 Focus"
)

# The audio speed / slow buttons (⏩ 🐢) on an audio card. Same shape as above: the
# callback layer calls `self.channel._edit_audio_and_reply(...)`, and the three names
# under it are what that method reaches for internally -- the download, the upload, and
# the size ceiling it refuses above. `_api_call_multipart` comes from a THIRD mixin and
# is the only thing `_send_audio_document` needs; the file-URL pair it also uses
# (`_get_file_path`, `_build_file_url`) already has explicit definitions on the class.
_CALLBACK_REACHABLE_AUDIO_METHODS = (
    "_edit_audio_and_reply",
    "_download_telegram_file",   # reached by _edit_audio_and_reply
    "_send_audio_document",      # reached by _edit_audio_and_reply
    "TELEGRAM_DOWNLOAD_LIMIT",   # read by _edit_audio_and_reply before it downloads
)

_CALLBACK_REACHABLE_API_METHODS = (
    "_api_call_multipart",       # reached by _send_audio_document
)

# Auto-heal. `/autoheal on` is a documented, user-facing toggle, and the AUTOMATIC path it
# turns on never ran: the trigger in _handle_cli_command is
# `if _heal_ctx is not None and hasattr(self, "_heal_failure")`, and the channel had no
# `_heal_failure`, so the condition was False for every failure the detector ever found.
# `_get_session_manager_safe` had the same shape one level down -- it reads
# `hasattr(self, "_has_feature")`, which was also False, so it always returned None and
# `_record_heal_event` returned early, meaning `/autoheal status` could never show an event
# either. Both degrade silently by construction; nothing was ever logged.
#
# The whole transitive closure is listed, computed to a fixed point rather than guessed: a
# mixin method's own `self._sibling()` resolves HERE too, so binding only the entry point
# moves the failure one frame deeper. `_active_heals` and `_pending_heal_ctx` are NOT here --
# `_heal_failure` already self-initialises them via `_init_autoheal_state`.
_AUTOHEAL_METHODS = (
    "_heal_failure",               # the entry point the failure detector calls
    "_autofix_with_report",
    "_build_heal_keyboard",
    "_edit_or_send",
    "_extract_missing_cmd",
    "_get_navig_config_path",
    "_get_session_manager_safe",
    "_handle_unknown_failure",
    "_init_autoheal_state",
    "_record_heal_event",
    "_report_heal_result",
    "_run_autofix",
    "_send_failure_with_keyboard",
    "_send_progress_message",
    # The heal keyboard's own buttons. This one at least SAID so -- the dispatch falls back
    # to "⚠️ Auto-Heal not available" -- but it is the same dead branch: the message is
    # honest and the feature still does nothing.
    "_dispatch_heal_callback",
    "_answer_callback",            # reached by _dispatch_heal_callback
    "_run_explain",                # reached by _dispatch_heal_callback
    "_run_investigate",            # reached by _dispatch_heal_callback
)

# `_features` is a CLASS attribute holding the feature set, not a method -- binding
# `_has_feature` without it resolves the method and then fails on the attribute it reads.
_FEATURE_METHODS = (
    "_has_feature",
    "_features",
)

# Forum topic routing: the whole closure of _get_thread_for_command, computed to a fixed
# point. `_forum_group_cache` / `_forum_topic_cache` are NOT listed -- `_ensure_forum_caches`
# creates them lazily, and the guard's lazy-init recogniser already knows the shape.
_FORUM_METHODS = (
    "_get_thread_for_command",   # the entry point _process_update calls
    "_get_forum_config",
    "_ensure_forum_caches",
    "_is_forum_group",
    "_ensure_topic",
    "_find_existing_topic",
    "_create_topic",
)

# Siblings that command handlers reach as `self._x()`. Command dispatch hands the handler
# `functools.partial(mixin_fn, channel)`, so inside it `self` IS the channel -- and a helper
# that lives only on the mixin is an AttributeError there:
_COMMAND_INTERNAL_METHODS = (
    "_start_system_prompt",       # /start -> "oops, hit an error: ... '_start_system_prompt'"
    "_maybe_reflect_on_journal",  # /journal: the reflection was skipped on EVERY entry
                                  # (caught, logged at WARN, never reached the user)
    "_handle_habits",             # bare /workout -> AttributeError
    "_handle_plan_cmd",
    "_handle_plans_cmd",
    "_handle_space",
    "_handle_user",
    "_parse_remindme_request",
    "_register_owner_commands",   # setMyCommands scoped to the operator's own DM
    "_plugin_menu_entries",       # plugin chat commands in the "/" menu
)

# The same shape in every other mixin the channel hands itself to. Each list is the
# mixin's full set of `self._sibling` names that the channel does not define itself;
# tests/regression/test_telegram_mixin_siblings_resolve.py recomputes it and fails on drift.
_AUTOHEAL_INTERNAL_METHODS = (
    "_send_autoheal_status",       # /autoheal status
)
_CHECKLIST_METHODS = (
    "_get_checklist_config",       # reached by _try_send_checklist
    "_try_send_checklist",
)
_INLINE_METHODS = (                # @bot <query> in any chat
    "_answer_inline_error",
    "_answer_inline_hint",
    "_answer_inline_locked",
    "_build_inline_results",
    "_get_inline_config",
    "_inline_ask_ai",
)
_MESH_METHODS = (                  # /mesh … commands
    "_mesh_enabled",
    "_mesh_get",
    "_unwrap",
)
_MESSAGING_METHODS = (             # /threads, /reply
    "_handle_messaging_threads",
    "_messaging_dispatch",
    "_messaging_reply_to_thread",
)
_VOICE_INTERNAL_METHODS = (        # spoken replies
    "_generate_audio_title",
    "_resolve_api_key",
    "_send_audio_bytes",
    "_send_voice_file",
    "_send_voice_reply",
    "_handle_audio_file_message",  # an .mp3/.wav sent to the bot: _process_update calls it
                                   # for the Transcribe/Identify/Info card, and it raised
                                   # AttributeError on every audio file instead
)

_MIXIN_BINDINGS = (
    (_TelegramCommandsMixin, _CALLBACK_REACHABLE_COMMAND_METHODS),
    (_TelegramCommandsMixin, _COMMAND_INTERNAL_METHODS),
    (_AutoHealMixin, _AUTOHEAL_INTERNAL_METHODS),
    (_TelegramMeshMixin, _MESH_METHODS),
    (_TelegramMessagingMixin, _MESSAGING_METHODS),
    (_TelegramVoiceMixin, _VOICE_INTERNAL_METHODS),
    *(((_TelegramInlineMixin, _INLINE_METHODS),) if HAS_INLINE else ()),
    *(((_TelegramChecklistMixin, _CHECKLIST_METHODS),) if HAS_CHECKLIST else ()),
    # The forum mixin is imported under try/except at the top of this module; bind it only
    # when that import succeeded, or a missing optional module would NameError here.
    *(((_TelegramForumMixin, _FORUM_METHODS),) if HAS_FORUM else ()),
    (_TelegramVoiceMixin, _CALLBACK_REACHABLE_AUDIO_METHODS),
    (_TelegramApiMixin, _CALLBACK_REACHABLE_API_METHODS),
    (_AutoHealMixin, _AUTOHEAL_METHODS),
    (_TelegramFeaturesMixin, _FEATURE_METHODS),
)

for _mixin, _names in _MIXIN_BINDINGS:
    for _name in _names:
        # getattr_static, not getattr: a plain getattr unwraps a @staticmethod into a bare
        # function, which setattr would then bind as an INSTANCE method -- the channel would
        # arrive as the first argument (`_start_system_prompt(self=tod, ...)`).
        _impl = inspect.getattr_static(_mixin, _name, None)
        if _impl is None:  # pragma: no cover - a rename should fail loudly, not silently unbind
            raise AttributeError(
                f"{_mixin.__name__} has no {_name!r}; the binding list is stale and the "
                f"callback layer would AttributeError on that button."
            )
        setattr(TelegramChannel, _name, _impl)
del _mixin, _names, _name, _impl
