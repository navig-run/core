"""
Telegram Inline Keyboard System for NAVIG Gateway — v2

Three keyboard profiles (max 2 rows, max 3 buttons/row):
  action   — NAVIG proposes something: [Approve] [Reject] [Details]
  expand   — Response was truncated:   [Show more] [Open in Deck]
  feedback — Normal reply:             [👍] [👎]
  none     — Greetings, acks, short conversational (no keyboard)

Callback data schema:  action:hash
  action = button action type
  hash   = 6-char SHA-256 key into CallbackStore
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from navig.core import i18n as _i18n
from navig.gateway.channels.telegram_utils import escape_mdv2 as _mdv2_escape  # noqa: F401

if TYPE_CHECKING:
    from navig.gateway.channels.telegram import TelegramChannel

logger = logging.getLogger(__name__)

# ────────────────────────────────────────────────────────────────
# Constants
# ────────────────────────────────────────────────────────────────

MAX_BUTTONS_PER_ROW = 3
MAX_ROWS = 2
MAX_EXPAND_ROWS = 5
MAX_BUTTON_TEXT = 28
#: A full-width row (one button) has room for more than a half-row button.
MAX_EXPLORE_BUTTON_TEXT = 40
MAX_CALLBACK_DATA = 64  # Telegram limit

# Button colours (Bot API ``InlineKeyboardButton.style``; Telegram clients released after
# 2026-02-09 render them, older ones show the default button — so it is always safe to send).
STYLE_PRIMARY = "primary"  # blue — the main way forward
STYLE_SUCCESS = "success"  # green — confirm / approve
STYLE_DANGER = "danger"  # red — cancel / destructive


def button_label(text: str, limit: int = MAX_BUTTON_TEXT) -> str:
    """*text* cut to *limit* characters, ending in "…" when cut — never mid-word with no
    sign that anything is missing ("Чем книга отличается от филь")."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rstrip()
    space = cut.rfind(" ")
    if space >= limit // 2:  # prefer a word boundary when one is reasonably close
        cut = cut[:space].rstrip(" ,;:-—")
    return cut + "…"


def styled(button: dict[str, str], style: str | None) -> dict[str, str]:
    """Add a colour to an inline button dict (no-op for ``None``)."""
    if style:
        button["style"] = style
    return button


class ContentCategory(str, Enum):
    """Categories used to decide which keyboard profile to use."""

    INFORMATIONAL = "info"
    COMPARISON = "compare"
    HOWTO = "howto"
    CODE = "code"
    OPINION = "opinion"
    LIST = "list"
    CONVERSATIONAL = "chat"
    ERROR = "error"


class KeyboardProfile(str, Enum):
    """Keyboard profile — determines which rows to show."""

    ACTION = "action"  # Approve/Reject/Details
    EXPAND = "expand"  # Show more / Open in Deck
    FEEDBACK = "feedback"  # 👍 👎
    NONE = "none"  # No keyboard


# ────────────────────────────────────────────────────────────────
# Content classifier (fast regex — no LLM call)
# ────────────────────────────────────────────────────────────────

_CODE_BLOCK = re.compile(r"```[\s\S]{10,}?```")
_NUMBERED_LIST = re.compile(r"(?m)^\s*\d+[\.\)]\s+.+", re.MULTILINE)
_BULLET_LIST = re.compile(r"(?m)^\s*[-*•]\s+.+", re.MULTILINE)
_COMPARISON_WORDS = re.compile(
    r"\b(pros?\b.*cons?|advantages?.*disadvantages?|"
    r"comparison|vs\.?|versus|differ|better|worse|"
    r"alternative|option\s+[a-d12-4])\b",
    re.IGNORECASE,
)
_HOWTO_SIGNALS = re.compile(
    r"\b(step\s+\d|first[\s,].*then|how\s+to|tutorial|"
    r"guide|instructions?|follow\s+these|here'?s?\s+how)\b",
    re.IGNORECASE,
)
_OPINION_SIGNALS = re.compile(
    r"\b(recommend|suggest|my\s+opinion|I\s+think|"
    r"personally|better\s+choice|prefer)\b",
    re.IGNORECASE,
)
_ERROR_SIGNALS = re.compile(
    r"\b(sorry|cannot|unable|don'?t\s+(know|understand)|"
    r"no\s+information|error|failed)\b",
    re.IGNORECASE,
)
_GREETING_SIGNALS = re.compile(
    r"^\s*(hey|hi|hello|good\s+(morning|afternoon|evening)|"
    r"glad|welcome|nice|thanks|thank\s+you|no\s+problem)",
    re.IGNORECASE,
)
_SHORT_ACK_MAX = 120  # responses shorter than this are likely acks/greetings
# Tier code → (tier name, display label) — shared by pms_ and mdl_sel_ handlers
_TIER_CODE_MAP: dict[str, tuple[str, str]] = {
    "s": ("small", "tg.kb.tier_small"),
    "b": ("big", "tg.kb.tier_big"),
    "c": ("coder_big", "tg.kb.tier_code"),
}


def classify_response(text: str) -> ContentCategory:
    """Classify an AI response into a content category (no LLM call)."""
    if _CODE_BLOCK.search(text):
        return ContentCategory.CODE
    if _COMPARISON_WORDS.search(text):
        return ContentCategory.COMPARISON
    if _HOWTO_SIGNALS.search(text):
        return ContentCategory.HOWTO
    if _ERROR_SIGNALS.search(text) and len(text) < 300:
        return ContentCategory.ERROR
    if _OPINION_SIGNALS.search(text):
        return ContentCategory.OPINION

    numbered = len(_NUMBERED_LIST.findall(text))
    bulleted = len(_BULLET_LIST.findall(text))
    if numbered >= 3 or bulleted >= 4:
        return ContentCategory.LIST

    if len(text) > 600:
        return ContentCategory.INFORMATIONAL

    return ContentCategory.CONVERSATIONAL


def choose_profile(
    ai_response: str,
    category: ContentCategory,
    *,
    has_approval: bool = False,
    has_suggestions: bool = False,
) -> KeyboardProfile:
    """
    Choose which keyboard profile to apply.

    Rules:
      1. If the response contains an approval request → ACTION
      2. If the response is short conversational / greeting / ack → NONE
      3. If the response is long (>500 chars) or has code → EXPAND
      4. If the model suggested follow-ups (EXPLORE_Q) → EXPAND, at any length
         that survived rule 2 — the suggestions are the point of the buttons
      5. Otherwise → NONE
    """
    if has_approval:
        return KeyboardProfile.ACTION

    # Short greetings, acks, errors — no buttons
    if len(ai_response) < _SHORT_ACK_MAX:
        return KeyboardProfile.NONE
    if category == ContentCategory.CONVERSATIONAL and len(ai_response) < 250:
        return KeyboardProfile.NONE
    if _GREETING_SIGNALS.match(ai_response):
        return KeyboardProfile.NONE
    if category == ContentCategory.ERROR and len(ai_response) < 300:
        return KeyboardProfile.NONE

    # Long responses or code → offer expand
    if len(ai_response) > 500 or category == ContentCategory.CODE:
        return KeyboardProfile.EXPAND
    if has_suggestions:
        return KeyboardProfile.EXPAND

    # Default → no buttons for short conversational replies.
    return KeyboardProfile.NONE


# ────────────────────────────────────────────────────────────────
# Callback data store (bounded in-memory)
# ────────────────────────────────────────────────────────────────


def _short_hash(text: str, length: int = 6) -> str:
    # sha256 used here for non-security short-key generation (callback data deduplication)
    return hashlib.sha256(text.encode()).hexdigest()[:length]


@dataclass
class CallbackEntry:
    """Stored context for a callback button."""

    action: str
    user_message: str
    ai_response: str
    category: str
    extra: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


class CallbackStore:
    """
    Bounded in-memory store: callback_data key → full context.
    Telegram limits callback_data to 64 bytes, so we store context here.

    TTL: entries expire after ttl_seconds (default 24h).
    """

    def __init__(self, max_entries: int = 500, ttl_seconds: int = 86400):
        self._store: dict[str, dict[str, Any]] = {}
        self._max = max_entries
        self._ttl = ttl_seconds

    def put(self, key: str, entry: Any, ttl: int | None = None) -> None:
        self._expire_old()
        if len(self._store) >= self._max:

            def _created_at_value(item: tuple[str, Any]) -> float:
                value = item[1]
                if isinstance(value, dict):
                    return float(value.get("created_at", 0.0))
                return float(getattr(value, "created_at", 0.0))

            items = sorted(self._store.items(), key=_created_at_value)
            to_remove = len(items) // 5 or 1
            for k, _ in items[:to_remove]:
                del self._store[k]
        self._store[key] = {
            "value": entry,
            "created_at": time.time(),
            "ttl": int(ttl if ttl is not None else self._ttl),
        }

    def get(self, key: str) -> Any | None:
        payload = self._store.get(key)
        if payload is None:
            return None

        # Backward compatibility: legacy direct storage of CallbackEntry/Any
        if not isinstance(payload, dict):
            created_at = float(getattr(payload, "created_at", 0.0))
            if time.time() - created_at > self._ttl:
                del self._store[key]
                return None
            return payload

        # Check TTL
        created_at = float(payload.get("created_at", 0.0))
        ttl = int(payload.get("ttl", self._ttl))
        if time.time() - created_at > ttl:
            del self._store[key]
            return None
        return payload.get("value")

    def remove(self, key: str) -> None:
        self._store.pop(key, None)

    def _expire_old(self) -> None:
        """Remove entries older than TTL."""
        now = time.time()
        expired: list[str] = []
        for k, v in self._store.items():
            if isinstance(v, dict):
                created_at = float(v.get("created_at", 0.0))
                ttl = int(v.get("ttl", self._ttl))
                is_expired = now - created_at > ttl
            else:
                created_at = float(getattr(v, "created_at", 0.0))
                is_expired = now - created_at > self._ttl
            if is_expired:
                expired.append(k)
        for k in expired:
            del self._store[k]


_callback_store = CallbackStore()


def get_callback_store() -> CallbackStore:
    return _callback_store


# ────────────────────────────────────────────────────────────────
# ResponseKeyboardBuilder
# ────────────────────────────────────────────────────────────────


class ResponseKeyboardBuilder:
    """
    Builds an InlineKeyboardMarkup (list-of-lists-of-dicts) using one of
    three profiles: action, expand, feedback — or returns None.

    Max 2 rows × 3 buttons. Buttons shown only when they save typing.
    """

    def __init__(self, store: CallbackStore | None = None):
        self.store = store or get_callback_store()

    def build(
        self,
        ai_response: str,
        user_message: str = "",
        message_id: int = 0,
        *,
        profile_override: str | None = None,
        approval_actions: list[dict[str, str]] | None = None,
        explore_questions: list[str] | None = None,
    ) -> list[list[dict[str, str]]] | None:
        """
        Build inline keyboard for an AI response.

        Args:
            ai_response: The AI-generated text.
            user_message: The original user message.
            message_id: Telegram message ID.
            profile_override: Force a profile ("action"/"expand"/"feedback"/"none").
            approval_actions: For action profile — list of {"label": ..., "action": ...}
                with optional "request_id" to bind callback responses to an approval request.

        Returns:
            List of button rows, or None.
        """
        category = classify_response(ai_response)
        has_approval = bool(approval_actions)
        has_suggestions = bool(explore_questions)

        if profile_override:
            try:
                profile = KeyboardProfile(profile_override)
            except ValueError:
                profile = choose_profile(
                    ai_response,
                    category,
                    has_approval=has_approval,
                    has_suggestions=has_suggestions,
                )
        else:
            profile = choose_profile(
                ai_response,
                category,
                has_approval=has_approval,
                has_suggestions=has_suggestions,
            )

        if profile == KeyboardProfile.NONE:
            return None

        msg_hash = _short_hash(f"{user_message}:{message_id}")
        rows: list[list[dict[str, str]]] = []

        if profile == KeyboardProfile.ACTION:
            rows = self._build_action_rows(
                msg_hash, user_message, ai_response, category, approval_actions
            )
        elif profile == KeyboardProfile.EXPAND:
            rows = self._build_expand_rows(
                msg_hash,
                user_message,
                ai_response,
                category,
                explore_questions=list(explore_questions or []),
            )
        elif profile == KeyboardProfile.FEEDBACK:
            rows = self._build_feedback_rows(msg_hash, user_message, ai_response)

        if not rows:
            return None
        if profile == KeyboardProfile.EXPAND:
            return rows[:MAX_EXPAND_ROWS]
        return rows[:MAX_ROWS]

    # ── Profile builders ──

    def _make_button(
        self,
        text: str,
        action: str,
        msg_hash: str,
        user_message: str = "",
        ai_response: str = "",
        extra: dict[str, Any] | None = None,
        style: str | None = None,
    ) -> dict[str, str]:
        label = button_label(text)
        cb_key = f"{action}:{msg_hash}"
        if len(cb_key) > MAX_CALLBACK_DATA:
            digest = _short_hash(cb_key, length=12)
            action_max = max(1, MAX_CALLBACK_DATA - len(digest) - 1)
            cb_key = f"{action[:action_max]}:{digest}"

        self.store.put(
            cb_key,
            CallbackEntry(
                action=action,
                user_message=user_message,
                ai_response=ai_response[:3000],
                category=classify_response(ai_response).value,
                extra=extra or {},
            ),
        )
        return styled({"text": label, "callback_data": cb_key}, style)

    def _build_action_rows(
        self,
        msg_hash: str,
        user_message: str,
        ai_response: str,
        category: ContentCategory,
        approval_actions: list[dict[str, str]] | None = None,
    ) -> list[list[dict[str, str]]]:
        """Action profile: [Approve] [Alternative] [Cancel] or custom."""
        if approval_actions:
            row = []
            for item in approval_actions[:MAX_BUTTONS_PER_ROW]:
                request_id = str(item.get("request_id", "")).strip()
                extra = {"request_id": request_id} if request_id else None
                row.append(
                    self._make_button(
                        item["label"],
                        item["action"],
                        msg_hash,
                        user_message,
                        ai_response,
                        extra=extra,
                    )
                )
            return [row]

        lang = _reply_language(ai_response)
        # Default approval pattern
        return [
            [
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.approve"),
                    "approve",
                    msg_hash,
                    user_message,
                    ai_response,
                    style=STYLE_SUCCESS,
                ),
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.alternative"),
                    "alternative",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.cancel"),
                    "cancel",
                    msg_hash,
                    user_message,
                    ai_response,
                    style=STYLE_DANGER,
                ),
            ]
        ]

    def _build_expand_rows(
        self,
        msg_hash: str,
        user_message: str,
        ai_response: str,
        category: ContentCategory,
        explore_questions: list[str] | None = None,
    ) -> list[list[dict[str, str]]]:
        """
        Expand profile: context-aware row 1 + optional explore row 2.

        Row 1 adapts to content:
          CODE  → [Explain] [Copy code]
          HOWTO → [Go Deeper] [Show steps]
          Other → [Go Deeper] [Rephrase]
        Row 2 → contextual explore questions (replaces legacy 👍/👎 feedback).
        """
        # Minimal language detection check based on cyrillic characters
        lang = _reply_language(ai_response)

        # Row 1 — contextual actions
        if category == ContentCategory.CODE:
            row1 = [
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.explain"),
                    "explain",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.copy_code"),
                    "copy_code",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
            ]
        elif category == ContentCategory.HOWTO:
            row1 = [
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.deeper"),
                    "dig_deeper",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.steps"),
                    "show_steps",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
            ]
        elif category == ContentCategory.COMPARISON:
            row1 = [
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.compare"),
                    "table_fmt",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.recommend"),
                    "recommend",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
            ]
        else:
            row1 = [
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.deeper"),
                    "dig_deeper",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
                self._make_button(
                    _i18n.t_in(lang, "tg.reply.new_ideas"),
                    "new_ideas",
                    msg_hash,
                    user_message,
                    ai_response,
                ),
            ]

        rows: list[list[dict[str, str]]] = [row1]

        # Row 2 — contextual explore questions (replaces legacy 👍/👎 feedback).
        # Each question is stored in CallbackStore and rendered as a button that
        # routes through _handle_ask_followup_callback like a user-typed message.
        if explore_questions:
            normalized: list[str] = []
            seen: set[str] = set()
            for q in explore_questions:
                q_clean = (q or "").strip()
                if not q_clean:
                    continue
                q_key_norm = q_clean.lower()
                if q_key_norm in seen:
                    continue
                seen.add(q_key_norm)
                normalized.append(q_clean)

            if len(normalized) < _EXPLORE_Q_MIN:
                for fallback in _explore_fallbacks(lang):
                    fallback_key = fallback.lower()
                    if fallback_key in seen:
                        continue
                    seen.add(fallback_key)
                    normalized.append(fallback)
                    if len(normalized) >= _EXPLORE_Q_MIN:
                        break

            for idx, q in enumerate(normalized[:_EXPLORE_Q_MAX]):
                q_key = f"eq{idx}:{msg_hash}"
                self.store.put(_FOLLOWUP_STORE_PREFIX + q_key, q)
                cb = _FOLLOWUP_CB_PREFIX + q_key
                if len(cb) <= MAX_CALLBACK_DATA:
                    # Full-width row: room for a longer label than a half-row button.
                    # Blue — these are the main way to continue the conversation.
                    rows.append(
                        [
                            styled(
                                {
                                    "text": button_label(q, MAX_EXPLORE_BUTTON_TEXT),
                                    "callback_data": cb,
                                },
                                STYLE_PRIMARY,
                            )
                        ]
                    )

        return rows

    def _build_feedback_rows(
        self,
        msg_hash: str,
        user_message: str,
        ai_response: str,
    ) -> list[list[dict[str, str]]]:
        """Legacy feedback profile — 👍/👎 removed. Returns no buttons."""
        return []

    async def _answer(self, callback_id: str, text: str = "", show_alert: bool = False) -> None:
        """Acknowledge a Telegram callback query."""
        from navig.gateway.channels.telegram_utils import answer_callback_query

        await answer_callback_query(self.channel, callback_id, text)

    async def _handle_evening_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle evening summary inline action buttons (eve:{action}).

        Actions
        -------
        log_shipped   — redraws the card as a picker of the last things logged; a tap
                        logs those words (``eve:set:shipped:<i>``), "type something
                        new" arms the reply capture (``eve:type:shipped``)
        plan_tomorrow — the same picker, for tomorrow's anchor
        cancel        — puts the evening card back the way it was
        backup_check  — runs ``navig backup show`` and replies with a Refresh button
        dnd_on        — activates DND (chat_mode=sleep + notifications_enabled=False)
        dnd_off       — reverts DND (chat_mode=work + notifications_enabled=True)
        """
        import asyncio as _asyncio

        from navig.core.i18n import t as _t

        action = cb_data.split(":", 1)[1] if ":" in cb_data else cb_data

        if action in ("log_shipped", "plan_tomorrow"):
            # The evening card IS the screen. Pressing its button redraws that same
            # message as the picker, so the operator never gets a question where he
            # expected an answer — and a cancel puts the card back where it was.
            kind = "shipped" if action == "log_shipped" else "priority"
            await self._eve_show_picker(kind, cb_id, chat_id, message_id, user_id)
            return

        if action.startswith("type:"):
            await self._eve_ask(action.split(":", 1)[1], cb_id, chat_id, message_id, user_id)
            return

        if action == "cancel":
            await self._answer(cb_id, "")
            await self._eve_render_evening(chat_id, message_id)
            return

        if action.startswith("set:"):
            await self._eve_pick(action, cb_id, chat_id, message_id, user_id)
            return

        if action == "backup_check":
            await self._answer(cb_id, _t("briefing.toast.backup"))
            _refresh_kb = [
                [{"text": _t("briefing.button.refresh"), "callback_data": "eve:backup_check"}]
            ]
            try:
                import subprocess as _subprocess
                from datetime import datetime as _dt

                result = await _asyncio.to_thread(
                    lambda: _subprocess.run(
                        ["navig", "backup", "show", "--plain"],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                )
                out = (result.stdout or "").strip()
                err = (result.stderr or "").strip()
                body = out or err or _t("briefing.backup.empty")
                if len(body) > 3500:
                    body = body[:3500] + "\n…(truncated)"
                ts = _dt.now().strftime("%H:%M")
                await self.channel.send_message(
                    chat_id,
                    f"💾 <b>{html.escape(_t('briefing.backup.title'))}</b>  <i>· {ts}</i>"
                    f"\n\n<pre>{html.escape(body)}</pre>",
                    parse_mode="HTML",
                    keyboard=_refresh_kb,
                )
            except Exception as exc:
                logger.warning("eve:backup_check error: %s", exc)
                await self.channel.send_message(
                    chat_id,
                    "⚠️ "
                    + html.escape(_t("briefing.backup.failed", command="\x00")).replace(
                        "\x00", "<code>navig backup show</code>"
                    ),
                    parse_mode="HTML",
                    keyboard=_refresh_kb,
                )
            return

        if action == "dnd_on":
            await self._answer(cb_id, _t("briefing.toast.dnd_on"))
            try:
                from navig.agent.proactive.user_state import get_user_state_tracker

                tracker = get_user_state_tracker()
                # DND is its own preference now (the agent mode never gates it);
                # a refused write is logged — it used to be a silent no-op.
                if tracker.set_preference("dnd_enabled", True) is False:
                    logger.warning("eve:dnd_on: dnd_enabled was not saved")
                tracker.set_preference("notifications_enabled", False)
            except Exception as exc:
                logger.warning("eve:dnd_on preference error: %s", exc)
            _wake_kb = [[{"text": _t("briefing.button.dnd_off"), "callback_data": "eve:dnd_off"}]]
            await self.channel.send_message(
                chat_id,
                f"🌑 <b>{html.escape(_t('briefing.dnd.on'))}</b>\n"
                f"<i>{html.escape(_t('briefing.dnd.on_hint'))}</i>",
                parse_mode="HTML",
                keyboard=_wake_kb,
            )
            return

        if action == "dnd_off":
            await self._answer(cb_id, _t("briefing.toast.dnd_off"))
            try:
                from navig.agent.proactive.user_state import get_user_state_tracker

                tracker = get_user_state_tracker()
                if tracker.set_preference("dnd_enabled", False) is False:
                    logger.warning("eve:dnd_off: dnd_enabled was not saved")
                tracker.set_preference("notifications_enabled", True)
            except Exception as exc:
                logger.warning("eve:dnd_off preference error: %s", exc)
            await self.channel.send_message(
                chat_id,
                f"☀️ <b>{html.escape(_t('briefing.dnd.off'))}</b>",
                parse_mode="HTML",
            )
            return

        # Unknown action — acknowledge silently
        await self._answer(cb_id, "")

    # ── Evening card: the screens behind its buttons ──────────────────────
    #
    # "✅ What got done" used to answer with a sentence asking the operator to type
    # what he shipped. At 18:00 that is the worst possible request: the day is a
    # blur, the keyboard is a phone, and the answer already exists — he logged it on
    # previous evenings. The button now redraws the same message as a picker of the
    # last few things he logged, one tap each, with "type something new" and
    # "cancel" as the two ways out. Every path edits in place.

    async def _eve_edit_card(self, chat_id: int, message_id: int, card: Any) -> None:
        """Draw *card* in the message the button lives on (fresh message as fallback)."""
        edited = None
        try:
            edited = await self.channel.edit_rich_message(
                chat_id,
                message_id,
                html=card.rich_html(),
                fallback_html=card.classic_html(),
                keyboard=card.keyboard(),
            )
        except Exception as exc:  # noqa: BLE001 — a card edit never owns the callback
            logger.debug("eve card edit failed: %s", exc)
        if edited is not None:
            return
        try:
            await self.channel.send_message(
                chat_id, card.classic_html(), parse_mode="HTML", keyboard=card.keyboard()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("eve card send failed: %s", exc)

    async def _handle_reminder_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Done / +1 h on a reminder ping (``rem:{action}:{id}``).

        Both actions reshape the message the button lives on: the ping becomes the
        record of what happened, instead of a dead card with live-looking buttons.
        """
        import asyncio as _asyncio
        from datetime import datetime as _dt
        from datetime import timezone as _tz

        from navig.core.i18n import t as _t

        bits = cb_data.split(":")
        action = bits[1] if len(bits) > 1 else ""
        try:
            reminder_id = int(bits[2])
        except (IndexError, ValueError):
            await self._answer(cb_id, _t("reminder.toast.expired"))
            return

        def _store():
            from navig.store.runtime import get_runtime_store

            return get_runtime_store()

        store = _store()
        row = store.get_reminder(reminder_id) if hasattr(store, "get_reminder") else None
        # The buttons live on a DELIVERED ping, which delivery already marked completed.
        if not row or (int(row.get("completed") or 0) and not store.is_delivered(row)):
            await self._answer(cb_id, _t("reminder.toast.closed"))
            return

        msg = str(row.get("message") or "").strip()
        header = _t("notify.reminder.header")

        if action == "done":
            store.acknowledge_reminder(reminder_id)
            await self._rem_show(chat_id, message_id, header, msg, state=_t("reminder.state.done"))
            await self._answer(cb_id, _t("reminder.toast.done"))
            return

        if action == "snooze":
            stamp = await _asyncio.to_thread(
                store.snooze_reminder, reminder_id, seconds=3600, reopen_delivered=True
            )
            due_unix = None
            if stamp:
                try:
                    due_unix = int(
                        _dt.fromisoformat(str(stamp).rstrip("Z"))
                        .replace(tzinfo=_tz.utc)
                        .timestamp()
                    )
                except Exception:  # noqa: BLE001 — a bad stamp only loses the countdown
                    due_unix = None
            await self._rem_show(
                chat_id,
                message_id,
                header,
                msg,
                state=_t("reminder.state.snoozed"),
                due_unix=due_unix,
            )
            await self._answer(cb_id, _t("reminder.toast.snoozed"))
            return

        await self._answer(cb_id, _t("reminder.toast.expired"))

    async def _rem_show(
        self,
        chat_id: int,
        message_id: int,
        header: str,
        msg: str,
        *,
        state: str,
        due_unix: int | None = None,
    ) -> None:
        """Redraw the tapped ping in place with *state* appended; never raise."""
        try:
            from navig.telegram.reminder_card import state_card

            card = state_card(header, msg, state=state, due_unix=due_unix)
        except Exception as exc:  # noqa: BLE001 — the toast already told the operator
            logger.debug("reminder state card build failed: %s", exc)
            return
        try:
            edited = await self.channel.edit_rich_message(
                chat_id,
                message_id,
                html=card.rich_html(),
                fallback_html=card.classic_html(),
                keyboard=card.keyboard(),
            )
            if edited is not None:
                return
        except Exception as exc:  # noqa: BLE001
            logger.debug("reminder state edit failed: %s", exc)
        try:
            await self.channel.send_message(
                chat_id,
                card.classic_html(),
                parse_mode="HTML",
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("reminder state fallback send failed: %s", exc)

    def _eve_picks_write(self, user_id: int, chat_id: int, kind: str, picks: list[str]) -> None:
        """Remember what the picker's numbered buttons meant.

        A callback payload is capped at 64 bytes, so the button carries an index and
        the words stay here. Written at render time, because the list the operator is
        looking at is the list the tap has to mean.
        """
        try:
            from navig.store.runtime import get_runtime_store

            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            ctx = dict(state.get("context") or {})
            saved = dict(ctx.get("eve_picks") or {})
            saved[kind] = list(picks)
            ctx["eve_picks"] = saved
            store.set_ai_state(
                # `set_ai_state` has no `channel` parameter and REQUIRES `mode`; `persona`
                # must be passed too, or the UPSERT erases the stored persona.
                user_id=user_id,
                chat_id=chat_id,
                mode=state.get("mode") or "inactive",
                persona=state.get("persona"),
                context=ctx,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("eve_picks not saved: %s", exc)

    def _eve_pick_text(self, user_id: int, kind: str, index: int) -> str:
        try:
            from navig.store.runtime import get_runtime_store

            state = get_runtime_store().get_ai_state(user_id) or {}
            saved = (state.get("context") or {}).get("eve_picks") or {}
            return str((saved.get(kind) or [])[index])
        except Exception:  # noqa: BLE001 — a stale tap is answered, not crashed
            return ""

    async def _eve_render_evening(self, chat_id: int, message_id: int) -> None:
        """Put the evening card back, showing whatever is logged right now."""
        from datetime import datetime as _dt

        from navig.telegram import briefing_cards

        shipped = ""
        priority = ""
        try:
            from navig.agent.proactive import eve_log

            today = eve_log.get_today()
            shipped = str(today.get("shipped") or "")
            priority = str(today.get("priority") or "")
        except Exception as exc:  # noqa: BLE001
            logger.debug("eve_log read failed: %s", exc)
        card = briefing_cards.evening_card(_dt.now(), shipped=shipped, priority=priority)
        await self._eve_edit_card(chat_id, message_id, card)

    async def _eve_show_picker(
        self, kind: str, cb_id: str, chat_id: int, message_id: int, user_id: int
    ) -> None:
        from datetime import datetime as _dt

        from navig.core.i18n import t as _t
        from navig.telegram import briefing_cards

        if kind not in briefing_cards.PICK_KINDS:
            await self._answer(cb_id, "")
            return
        picks = (
            briefing_cards.recent_shipped()
            if kind == "shipped"
            else briefing_cards.recent_priorities()
        )
        self._eve_picks_write(user_id, chat_id, kind, picks)
        if cb_id:
            await self._answer(cb_id, _t("briefing.toast.pick"))
        await self._eve_edit_card(
            chat_id, message_id, briefing_cards.pick_card(_dt.now(), kind, picks)
        )

    async def _eve_pick(
        self, action: str, cb_id: str, chat_id: int, message_id: int, user_id: int
    ) -> None:
        """A numbered choice was tapped: log those exact words, redraw the card."""
        from navig.core.i18n import t as _t
        from navig.telegram import briefing_cards

        parts = action.split(":", 2)
        kind = parts[1] if len(parts) > 1 else ""
        raw_index = parts[2] if len(parts) > 2 else ""
        if kind not in briefing_cards.PICK_KINDS or not raw_index.isdigit():
            await self._answer(cb_id, "")
            return
        text = self._eve_pick_text(user_id, kind, int(raw_index))
        if not text:
            # The stored list is gone (a restart, a different chat): never log a
            # guess. Re-open the picker so the tap costs one step, not a wrong entry.
            await self._answer(cb_id, _t("briefing.toast.pick_stale"))
            await self._eve_show_picker(kind, "", chat_id, message_id, user_id)
            return
        try:
            from navig.agent.proactive import eve_log

            if kind == "shipped":
                eve_log.save_shipped(text)
            else:
                eve_log.save_priority(text)
        except Exception as exc:  # noqa: BLE001 — an unwritten entry is reported, not shown
            logger.warning("eve pick save failed: %s", exc)
            await self._answer(cb_id, _t("briefing.toast.pick_stale"))
            return
        await self._answer(cb_id, _t("briefing.toast.picked"))
        await self._eve_render_evening(chat_id, message_id)

    async def _eve_ask(
        self, kind: str, cb_id: str, chat_id: int, message_id: int, user_id: int
    ) -> None:
        """Free text: arm the reply capture and ask once, then restore the card."""
        from navig.core.i18n import t as _t
        from navig.telegram import briefing_cards

        if kind not in briefing_cards.PICK_KINDS:
            await self._answer(cb_id, "")
            return
        await self._answer(
            cb_id, _t("briefing.toast.shipped" if kind == "shipped" else "briefing.toast.priority")
        )
        try:
            from navig.store.runtime import get_runtime_store

            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            ctx = dict(state.get("context") or {})
            ctx["eve_pending"] = {"active": True, "type": kind}
            store.set_ai_state(
                # `set_ai_state` has no `channel` parameter and REQUIRES `mode`; this call
                # raised TypeError every time. `persona` must be passed too — the UPSERT
                # does `persona = excluded.persona`, so omitting it erases the user's
                # persona. Shape matches the canonical callers in telegram.py.
                user_id=user_id,
                chat_id=chat_id,
                mode=state.get("mode") or "inactive",
                persona=state.get("persona"),  # None keeps the stored persona
                context=ctx,
            )
        except Exception as exc:
            logger.debug("eve_pending set failed: %s", exc)
        await self.channel.send_message(
            chat_id, briefing_cards.prompt_html(kind), parse_mode="HTML"
        )
        # The picker's job is done; the prompt is the live message now. Put the
        # evening card back so the chat does not keep a stale question menu.
        await self._eve_render_evening(chat_id, message_id)

    async def _handle_morning_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle morning briefing inline buttons (morn:{action}).

        Actions
        -------
        anchor_ok  — user confirms yesterday's priority is still their anchor today
        """
        action = cb_data.split(":", 1)[1] if ":" in cb_data else cb_data

        if action == "anchor_ok":
            from navig.core.i18n import t as _t

            await self._answer(cb_id, _t("briefing.toast.anchor_ok"))
            await self.channel.send_message(
                chat_id,
                f"📌 <b>{html.escape(_t('briefing.anchor.locked'))}</b>",
                parse_mode="HTML",
            )
            return

        # Unknown action — acknowledge silently
        await self._answer(cb_id, "")


# ────────────────────────────────────────────────────────────────
# CallbackHandler
# ────────────────────────────────────────────────────────────────

# ── Dig Deeper — prompt/regex constants (no inline literals in methods) ──────
#
# The LLM is asked to append a follow-up question using a fixed marker line so
# it can be stripped from the displayed text and stored for the ↗️ button.
_DIG_DEEPER_FOLLOWUP_MARKER: str = "FOLLOW_UP_QUESTION:"
_DIG_DEEPER_PROMPT: str = (
    'The user asked: "{user_message}"\n\n'
    'Your initial answer was:\n"""\n{ai_response}\n"""\n\n'
    "Go significantly deeper. Expand with additional context, nuance, examples, "
    "edge cases, or a different angle the user may not have considered. "
    "After your expanded answer, on a NEW LINE write exactly:\n"
    f"{_DIG_DEEPER_FOLLOWUP_MARKER} <one natural follow-up question the user is likely to have>"
)
_REPHRASE_PROMPT: str = (
    'The user asked: "{user_message}"\n\n'
    'Your answer was:\n"""\n{ai_response}\n"""\n\n'
    "Rephrase the answer using a different structure, tone, or level of detail "
    "to make the information clearer or more engaging."
)
# Prompt used by the 🔁 Fresh Ideas button — generates new explore suggestions
# (questions AND actions) without touching the response text.
_NEW_IDEAS_PROMPT: str = (
    'The user asked: "{user_message}"\n\n'
    'You answered:\n"""\n{ai_response}\n"""\n\n'
    "Generate 5 fresh follow-up ideas — a creative mix of questions and short action "
    "prompts (e.g. 'List all films by this actor', 'Compare with similar works', "
    "'Show timeline of events'). Each item must be ≤8 words. "
    "Reply with ONLY a single line in this exact format, no other text:\n"
    "EXPLORE_Q: [item 1] | [item 2] | [item 3] | [item 4] | [item 5]"
)
# Matches the marker + the follow-up question appended by the LLM.
_FOLLOWUP_EXTRACT_RE = re.compile(
    r"\n+" + re.escape(_DIG_DEEPER_FOLLOWUP_MARKER) + r"\s*(.+)$",
    re.DOTALL,
)
# Store key prefix for follow-up questions keyed by msg_hash.
_FOLLOWUP_STORE_PREFIX: str = "followup:"
# Label prefix shown on the inline button.
_FOLLOWUP_BTN_LABEL: str = "\u2197\ufe0f Ask this"  # ↗️ Ask this
# Action prefix embedded in callback_data for follow-up buttons.
_FOLLOWUP_CB_PREFIX: str = "ask_followup:"

# ── Read-site button (web_fetch a result URL on demand) ──────────────────────
# The conversational tier has no tools, so when the model offered "want me to dig
# into <site>?" the follow-up "yes" landed tool-less and answered "can't access web
# directly". Instead we attach a button that fetches the URL on tap and posts an
# LLM summary — the capability the prose promised, delivered for real.
_WEBFETCH_CB_PREFIX: str = "wf:"  # callback_data prefix (short; URL is stored)
_WEBFETCH_STORE_PREFIX: str = "wf_url:"  # CallbackStore key prefix → {url, query}
_WEBFETCH_SUMMARY_PREFIX: str = "wf_sum:"  # CallbackStore key prefix → cached {body}
_WEBFETCH_SUMMARY_TTL: int = 900  # 15 min, matching web_fetch's own cache
_WEBFETCH_SUMMARY_PROMPT: str = (
    "You are reading a web page for a user.\n"
    "URL: {url}\nTitle: {title}\n"
    "{ask}"
    "Page content (may be truncated):\n{content}\n\n"
    "Respond concisely in the user's language, using short bullets. If the page does "
    "not cover what they asked, say so and summarize what the page IS about instead. "
    "If the content is thin or looks like an error/placeholder page, say so plainly "
    "instead of inventing details. Do not include an EXPLORE_Q line."
)
# The {ask} slot: anchor the summary to the user's original question when we have it,
# else fall back to a generic "what is this page" summary.
_WEBFETCH_ASK_WITH_QUERY: str = (
    'The user originally asked: "{query}". Answer THAT question using this page.\n\n'
)
_WEBFETCH_ASK_GENERIC: str = (
    "Summarize what this site/page is, its key sections, and any notable specifics.\n\n"
)
# The read-site fetch is two-stage, like the agent's browser_fetch tool: plain HTTP
# first (fast, cached), then a headless browser for JavaScript-rendered (SPA) pages
# whose real content the HTTP fetch never runs. Without the upgrade, 🔎 Read answered
# "no readable content" on React/Vue/Next sites — the very pages users most want read.
_WEBFETCH_JS_MIN_CHARS: int = 200  # HTTP text shorter than this ⇒ likely a JS-gated SPA


async def _read_url_content(url: str, *, max_chars: int = 6000) -> tuple[str, str, str]:
    """Return ``(text, title, method)`` of readable content for *url*.

    Tries the plain HTTP fetch first; if it fails or returns suspiciously thin content
    (the signature of a client-rendered SPA), upgrades to the two-stage ``browser_fetch``
    tool, which runs the page's JavaScript via headless Playwright and re-extracts. Both
    stages are SSRF-guarded. ``text`` is empty only when the page could not be read at
    all; ``method`` is ``"http"`` or the browser method used (e.g. ``"playwright"``).
    """
    from navig.tools import adaptive_read

    if adaptive_read.adaptive_enabled():
        # One reader owns every stage: at most one HTTP fetch, one light and one browser attempt.
        read = await adaptive_read.read_page(
            adaptive_read.ReadRequest(url=url, allow_browser=True, mode="text", max_chars=max_chars)
        )
        if read.status == "partial":
            return f"[{read.explain()}]\n{read.content}", read.title, f"partial:{read.engine}"
        return read.content, read.title, "http" if read.engine == "httpx" else read.engine

    text, title, method = "", "", "http"
    try:
        from navig.tools.web import web_fetch

        result = await asyncio.to_thread(web_fetch, url, extract_mode="text", max_chars=max_chars)
        if result.success:
            text = (result.text or "").strip()
            title = (result.title or "").strip()
    except Exception as exc:  # noqa: BLE001 — HTTP fetch is best-effort; browser stage follows
        logger.debug("read_url: HTTP fetch failed for %s: %s", url, exc)

    if len(text) >= _WEBFETCH_JS_MIN_CHARS:
        return text, title, method

    # Thin/empty ⇒ the page likely renders client-side. Upgrade to browser_fetch, which
    # re-fetches, detects the JS gate, and runs Playwright only when needed. Keep
    # whichever stage returned more readable text (never regress on the HTTP result).
    try:
        from navig.tools.browser_fetch import BrowserFetchTool

        res = await BrowserFetchTool().run({"url": url})
        if res.success and isinstance(res.output, dict):
            rendered = str(res.output.get("content") or "").strip()
            if len(rendered) > len(text):
                text = rendered[:max_chars]
                method = str(res.output.get("method") or "browser")
    except Exception as exc:  # noqa: BLE001 — no browser available ⇒ keep the HTTP text
        logger.debug("read_url: browser fallback failed for %s: %s", url, exc)

    return text, title, method


def build_read_site_button(
    url: str,
    store: "CallbackStore | None" = None,
    *,
    compact: bool = False,
    query: str = "",
    siblings: "list[str] | None" = None,
) -> dict | None:
    """Build a '🔎 Read <domain>' inline button that web_fetches *url* on tap.

    The URL, the user's original *query* (so the on-tap summary answers what they
    actually asked), and the *siblings* (the other result URLs from the same search,
    so the summary can offer to read the next source) are kept in the CallbackStore —
    Telegram's 64-byte callback_data can't hold them — and referenced by a short hash.
    ``compact`` drops the word "Read" so several buttons fit one row. Returns ``None``
    for a non-http URL or if the callback key would exceed the limit."""
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return None
    from urllib.parse import urlparse

    domain = (urlparse(u).netloc or u).replace("www.", "")
    # Key on (url, query) — NOT the URL alone. The stored payload carries the
    # per-search query + siblings, so two different searches that surface the SAME
    # url must get distinct callback_data and distinct store keys. Keying on the URL
    # alone let a later search overwrite an earlier button's payload, so tapping the
    # earlier (still-visible) button summarized against the wrong question (and, being
    # cross-chat, bled one user's query into another's button). The sibling list is
    # in the key too: the same url and query from a search with DIFFERENT results
    # otherwise overwrote the earlier button's siblings, so "read another source"
    # offered the later search's links. The summary cache stays keyed by (url, query).
    sibs = [s for s in (siblings or []) if s]
    sib_part = "\x1f".join(sibs)
    key = _short_hash(f"{u}\x00{(query or '').strip()}\x00{sib_part}", 12)
    cb = _WEBFETCH_CB_PREFIX + key
    if len(cb.encode()) > MAX_CALLBACK_DATA:
        return None
    payload: dict = {"url": u, "query": (query or "").strip()}
    if sibs:
        payload["siblings"] = sibs
    (store or get_callback_store()).put(_WEBFETCH_STORE_PREFIX + key, payload, ttl=3600)
    label = f"🔎 {domain}" if compact else _i18n.t("tg.kbd.btn_read", domain=domain)
    return {"text": label[:40], "callback_data": cb}


def build_read_site_buttons(
    urls: "list[str]",
    max_n: int = 3,
    store: "CallbackStore | None" = None,
    query: str = "",
) -> list[dict]:
    """A row of read-site buttons for the top result URLs, deduped by domain.

    The first (top) result keeps the fuller '🔎 Read <domain>' label; any further
    results are compact ('🔎 <domain>') so 2-3 fit one row. Skips non-http URLs and
    repeat domains, capped at *max_n*. *query* is the user's original message so each
    on-tap summary answers what they actually asked."""
    from urllib.parse import urlparse

    store = store or get_callback_store()
    # Dedupe by domain + cap FIRST — this picked set is the "siblings" each button
    # carries, so the on-tap summary can offer to read the OTHER sources.
    picked: list[str] = []
    seen: set[str] = set()
    for url in urls or []:
        u = (url or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        dom = (urlparse(u).netloc or u).replace("www.", "").lower()
        if not dom or dom in seen:
            continue
        seen.add(dom)
        picked.append(u)
        if len(picked) >= max_n:
            break

    out: list[dict] = []
    for u in picked:
        btn = build_read_site_button(
            u, store=store, compact=bool(out), query=query, siblings=picked
        )
        if btn:
            out.append(btn)
    return out


# ── Explore questions (contextual follow-ups injected into REASON-mode responses)
# The LLM appends a pipe-delimited list after a fixed marker line.
# extract_explore_questions() strips it from display and returns the questions
# so they can be rendered as inline 'explore' buttons (replacing legacy feedback).
from navig.agent.explore_marker import (  # noqa: E402 — re-exported; the marker is shared with agent history
    _EXPLORE_Q_MAX,
    extract_explore_questions,
    strip_explore_marker,
)

_EXPLORE_Q_MIN: int = 2  # always show at least this many contextual follow-ups
#: Locale pool (navig/locales/<lang>.json) of generic follow-ups, used when the
#: model suggested fewer than _EXPLORE_Q_MIN. Picked in the REPLY's language.
_EXPLORE_FALLBACKS_KEY = "telegram.explore.fallbacks"
_EXPLORE_FALLBACKS_EN: tuple[str, ...] = (
    "Want the key takeaways?",
    "Should I explain it simpler?",
    "Show me a quick summary",
)


#: The locales a reply's own buttons can be written in.
_REPLY_LANGS = ("en", "ru", "fr")


def _reply_language(text: str) -> str:
    """The language the buttons under a reply should speak: the reply's own.

    A reply follows the language of the question, which is not always the
    operator's setting, and its buttons should match the text above them. This
    used to be a Cyrillic test — Russian or English — so a French reply got
    English buttons. Script first (Cyrillic is unambiguous), then the
    conversation detector; anything it cannot place among the bot's locales
    falls back to the operator's language, or English when that is Russian
    (a Latin-script reply was not written in Russian).
    """
    sample = (text or "")[:800]
    if re.search(r"[А-Яа-яЁё]", sample):
        return "ru"
    try:
        current = _i18n.current_language()
    except Exception:  # noqa: BLE001
        current = "en"
    # The operator's language, where a Latin-script reply could be in it.
    latin_default = current if current in _REPLY_LANGS and current != "ru" else "en"
    try:
        from navig.agent.conv.language import _cached_detect  # noqa: PLC0415

        result = _cached_detect(sample)
    except Exception:  # noqa: BLE001 — a missing detector must not cost the buttons
        return latin_default
    # The script heuristic says "en" for ANY Latin text without visible French
    # markers — a code block, "OK, c'est fait" — so from it "en" only means "not
    # visibly French": the operator's own language is the better guess.
    if result.code == "en" and result.method != "langdetect":
        return latin_default
    return result.code if result.code in _REPLY_LANGS else latin_default


def _explore_fallbacks(lang: str | None = None) -> list[str]:
    """Generic follow-ups in *lang*; English if the locale pool is missing.

    ``None`` means a Latin-script reply: the operator's language unless that is
    Russian (then the reply itself was written in English).
    """
    try:
        from navig.core import i18n  # noqa: PLC0415

        if lang is None:
            current = i18n.current_language()
            lang = "en" if current == "ru" else current
        pool = i18n.shared().pool(_EXPLORE_FALLBACKS_KEY, lang=lang)
    except Exception:  # noqa: BLE001 — a missing translation must not drop the buttons
        pool = []
    return list(pool) or list(_EXPLORE_FALLBACKS_EN)


def _explore_suffix() -> str:
    """The instruction that makes a reply end with EXPLORE_Q (lazy: telegram.py imports us)."""
    try:
        from navig.gateway.channels.telegram import _EXPLORE_SUFFIX

        return _EXPLORE_SUFFIX
    except Exception:  # noqa: BLE001 — no suggestions is better than no answer
        return ""


def _html_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_EXPLORE_MARKER_FULL = "EXPLORE_Q:"


def hide_explore_partial(text: str) -> str:
    """Streaming-safe view of an in-progress reply: no marker, not even half of one.

    A live bubble is edited with the raw accumulated text, so without this the
    ``EXPLORE_Q: …`` line streamed in visibly — and stayed, if the final edit then
    failed. A trailing line that is still only a PREFIX of the marker (``EXPLO``)
    is held back too; once it diverges from the marker it shows on the next edit.
    """
    if not text:
        return text or ""
    cleaned = strip_explore_marker(text)
    if cleaned != text:
        return cleaned
    head, sep, tail = text.rpartition("\n")
    probe = re.sub(r"[*`\\\s]", "", tail).lstrip("_").upper().replace("：", ":")
    if len(probe) >= 2 and _EXPLORE_MARKER_FULL.startswith(probe):
        return head.rstrip() if sep else ""
    return text


_ACTION_PROMPTS: dict[str, str] = {
    "regen": (
        'The user asked: "{user_message}"\n'
        "Your previous answer was not satisfactory. "
        "Provide a better, more complete answer."
    ),
    "rephrase": _REPHRASE_PROMPT,
    "explain": ("Explain the following code clearly and concisely:\n\n{ai_response}"),
    "show_steps": ("Rewrite the following as a clear numbered step-by-step:\n\n{ai_response}"),
    "table_fmt": ("Reformat the following comparison into a clear table:\n\n{ai_response}"),
    "recommend": (
        "From the following comparison, give a clear recommendation "
        "with brief justification:\n\n{ai_response}"
    ),
    "fb_improve": (
        'The user asked: "{user_message}"\n'
        "Your previous answer was rated poorly. "
        "Provide a significantly improved answer."
    ),
    # Special handlers (no prompt template — handled in CallbackHandler directly)
    "dig_deeper": None,
    "new_ideas": None,  # 🔁 Fresh Ideas — re-generates explore buttons in-place
    "copy_code": None,
    "approve": None,
    "alternative": None,
    "cancel": None,
    "fb_up": None,
    "fb_down": None,
}

# ── Settings menu helpers ─────────────────────────────────────────────────────


def _audio_header_text(session: Any) -> str:
    """Header text for the /audio panel — shows reply routing at a glance."""
    tts_labels = {
        "auto": _i18n.t("tg.kbd.prov_auto"),
        "google_cloud": "Google",
        "edge": "Edge TTS",
        "openai": "OpenAI",
        "deepgram": "Deepgram",
    }
    voice_mode = getattr(session, "voice_response_to_voice", "text")
    text_mode = getattr(session, "voice_response_to_text", "text")
    grp = _i18n.t("tg.kbd.on" if getattr(session, "voice_in_groups", False) else "tg.kbd.off")
    tts = tts_labels.get(getattr(session, "tts_provider", "auto"), _i18n.t("tg.kbd.prov_auto"))

    return _i18n.t(
        "tg.kbd.settings_hdr_audio",
        voice=voice_mode,
        text=text_mode,
        groups=grp,
        provider=tts,
    )


# Backward-compat alias used in telegram.py import
_settings_header_text = _audio_header_text


def _settings_hub_text(session: Any) -> str:
    """Header text for the /settings hub panel."""
    try:
        from navig.gateway.channels.focus_modes import AGENT_MODES, DEFAULT_MODE

        # Session metadata (`agent_mode`, legacy `focus_mode` read fallback)…
        md = getattr(session, "metadata", None) or {}
        mode = md.get("agent_mode") or md.get("focus_mode") or None
        if not mode:
            # …else the live global preference (session copies are display-only
            # and may not exist yet).
            from navig.agent.proactive.user_state import get_user_state_tracker

            mode = get_user_state_tracker().get_preference("chat_mode", DEFAULT_MODE)
        if mode not in AGENT_MODES:
            mode = DEFAULT_MODE
        fm = AGENT_MODES[mode]
        mode_label = f"{fm.emoji} {mode}"
    except Exception as exc:
        logger.debug("agent mode lookup failed: %s", exc)
        mode_label = _i18n.t("tg.kbd.standard")

    tts_p = getattr(session, "tts_provider", "auto")
    vr = _i18n.t("tg.kbd.on" if getattr(session, "voice_replies", False) else "tg.kbd.off")
    ai_m = getattr(session, "ai_mode", "") or _i18n.t("tg.kbd.auto")
    return _i18n.t("tg.kbd.settings_hub", mode=mode_label, ai=ai_m, voice=vr, tts=tts_p)


def build_audio_keyboard(session: Any) -> list[list[dict[str, Any]]]:
    """Inline keyboard rows for /audio — input/output voice routing."""

    def _on(active: bool) -> str:
        return " ●" if active else ""

    voice_mode = getattr(session, "voice_response_to_voice", "text")
    text_mode = getattr(session, "voice_response_to_text", "text")
    grp_on = getattr(session, "voice_in_groups", False)
    tts_p = getattr(session, "tts_provider", "auto")

    provider_labels = {
        "auto": _i18n.t("tg.kbd.prov_auto"),
        "google_cloud": "Google",
        "edge": "Edge TTS",
        "openai": "OpenAI",
        "deepgram": "Deepgram",
        "openrouter": "Fish Audio",
        "mimo": "MiMo",
    }

    return [
        [
            {
                "text": f"{_i18n.t('tg.kb.voice_text')}{_on(voice_mode == 'text')}",
                "callback_data": "st_vrv_text",
            },
            {
                "text": f"{_i18n.t('tg.kb.voice_voice')}{_on(voice_mode == 'voice')}",
                "callback_data": "st_vrv_voice",
            },
            {
                "text": f"{_i18n.t('tg.kb.voice_auto')}{_on(voice_mode == 'auto')}",
                "callback_data": "st_vrv_auto",
            },
        ],
        [
            {
                "text": f"{_i18n.t('tg.kb.text_text')}{_on(text_mode == 'text')}",
                "callback_data": "st_vrt_text",
            },
            {
                "text": f"{_i18n.t('tg.kb.text_voice')}{_on(text_mode == 'voice')}",
                "callback_data": "st_vrt_voice",
            },
            {
                "text": f"{_i18n.t('tg.kb.text_off')}{_on(text_mode == 'off')}",
                "callback_data": "st_vrt_off",
            },
        ],
        [
            {
                "text": _i18n.t("tg.kb.group_voice_on" if grp_on else "tg.kb.group_voice_off"),
                "callback_data": "st_grp",
            },
        ],
        [
            {
                "text": _i18n.t(
                    "tg.kb.provider", name=provider_labels.get(tts_p, _i18n.t("tg.kbd.prov_auto"))
                ),
                "callback_data": "st_goto_voice",
            },
        ],
        [
            {"text": _i18n.t("tg.kb.tts_providers"), "callback_data": "st_goto_voice"},
            {"text": _i18n.t("tg.kb.all_settings"), "callback_data": "st_goto_settings"},
            {"text": _i18n.t("tg.kb.close"), "callback_data": "st_close"},
        ],
    ]


# Backward-compat alias
build_settings_keyboard = build_audio_keyboard


def build_settings_hub_keyboard(session: Any = None) -> list[list[dict[str, Any]]]:
    """Main /settings hub — pro inline navigation panel."""
    return [
        [
            {"text": _i18n.t("tg.kb.hub_voice"), "callback_data": "st_goto_audio"},
            {"text": _i18n.t("tg.kb.hub_providers"), "callback_data": "st_goto_providers"},
        ],
        [
            {"text": _i18n.t("tg.kb.hub_voice_keys"), "callback_data": "st_goto_voice_provider"},
            {"text": _i18n.t("tg.kb.hub_debug"), "callback_data": "st_goto_debug"},
        ],
        [
            # Someone hunting for a switch opens /settings first — this is the
            # natural home for "turn a whole feature off".
            {"text": _i18n.t("tg.kb.hub_extensions"), "callback_data": "xt:r"},
        ],
        [
            {"text": _i18n.t("tg.kb.close"), "callback_data": "st_close"},
        ],
    ]


class CallbackHandler:
    """Handle Telegram callback_query events (inline button presses)."""

    def __init__(self, channel: TelegramChannel):
        self.channel = channel
        self.store = get_callback_store()
        self._answered_callback_ids: set[str] = set()
        # Jobs running right now, keyed however the branch identifies "the same request".
        # Telegram issues a NEW callback_query id for every press, so `_answered_callback_ids`
        # cannot see a repeat press as a repeat — see `_single_flight`.
        self._jobs_inflight: set[tuple] = set()
        # {key: monotonic time the job completed} — see `_JOB_DEBOUNCE_S`.
        self._jobs_done: dict[tuple, float] = {}

    # How long a COMPLETED job keeps refusing its twin. In polling mode `_poll_updates`
    # processes updates serially, so the second press of a double-tap is only handled
    # after the first job has finished and released its key; without this window the
    # in-flight check never sees it and the job runs twice.
    _JOB_DEBOUNCE_S = 5.0

    def _claim_job(self, key: tuple) -> bool:
        """Mark *key* in flight; False when it is running or completed moments ago."""
        now = time.monotonic()
        done = getattr(self, "_jobs_done", None)
        if done is None:  # handlers built via __new__ (tests) skip __init__
            done = self._jobs_done = {}
        window = self._JOB_DEBOUNCE_S
        for stale in [k for k, t in done.items() if now - t >= window]:
            del done[stale]
        if key in self._jobs_inflight or key in done:
            return False
        self._jobs_inflight.add(key)
        return True

    def _release_job(self, key: tuple, *, completed: bool) -> None:
        """Free *key*; a job that completed keeps refusing its twin for the debounce
        window, a job that raised does not (an immediate retry must work)."""
        self._jobs_inflight.discard(key)
        if completed:
            done = getattr(self, "_jobs_done", None)
            if done is None:
                done = self._jobs_done = {}
            done[key] = time.monotonic()

    @asynccontextmanager
    async def _single_flight(self, key: tuple) -> AsyncIterator[bool]:
        """Yield True if this job may start, False if an identical one is already running
        or finished within the last `_JOB_DEBOUNCE_S` seconds.

        For a callback that costs real money or posts a message, a double-tap is not a
        harmless repeat: it runs the LLM twice and puts two answers in the chat. Callback-id
        dedupe cannot help — every press carries a fresh id — so the key must describe the
        REQUEST (chat, user, what was asked), not the press.

        Always releases: a raising job must not wedge the button forever.
        """
        if not self._claim_job(key):
            yield False
            return
        completed = False
        try:
            yield True
            completed = True
        finally:
            self._release_job(key, completed=completed)

    async def _handle_mode_repair(
        self, cb_id: str, cb_data: str, chat_id: int, message_id: int | None
    ) -> None:
        """The body of the heartbeat "🔁 Switch to a working model" callback."""
        await self._answer(cb_id, _i18n.t("tg.kbd.finding_model"))
        outcomes: list = []
        try:
            import asyncio as _aio

            from navig.llm.mode_repair import outcome_text, repair_modes

            outcomes = await _aio.to_thread(
                repair_modes, cb_data[len("hbfix:"):].split(",")
            )
            reply = outcome_text(outcomes)
        except Exception as _hb_err:  # noqa: BLE001
            logger.warning("mode repair callback error: %s", _hb_err)
            reply = _i18n.t("tg.kb.repair_failed", error=_hb_err)
        if outcomes and any(o.ok for o in outcomes) and message_id:
            failed = [o.mode for o in outcomes if not o.ok]
            if not failed:
                # Every mode answered; leave no second tap that would
                # re-point an already-fixed mode.
                await self.channel.edit_message_reply_markup(chat_id, message_id, None)
            else:
                # A partial repair must keep the FAILED modes retryable: the reply
                # reports them unchanged, and deleting the button would strand them
                # (mode probing otherwise only runs once a day).
                from navig.heartbeat.alert_text import repair_keyboard_for_modes

                await self.channel.edit_message_reply_markup(
                    chat_id, message_id, repair_keyboard_for_modes(failed)
                )
        await self.channel.send_message(chat_id, reply, parse_mode="HTML")

    async def handle(self, callback_query: dict[str, Any]) -> None:
        cb_id = callback_query.get("id", "")
        cb_data = callback_query.get("data", "")
        message = callback_query.get("message", {})
        chat_id = message.get("chat", {}).get("id")
        message_id = message.get("message_id")
        user = callback_query.get("from", {})
        user_id = user.get("id")

        if not chat_id or not cb_data:
            # Not loggable-as-debug: this branch answers only a tiny toast, so
            # a press dropped here looked like nothing happened at all.
            logger.warning(
                "callback dropped: chat_id=%s cb_data=%r message=%s",
                chat_id,
                cb_data,
                "present" if message.get("message_id") else "MISSING",
            )
            await self._answer(cb_id, _i18n.t("tg.kbd.invalid_cb"))
            return

        try:
            # ── Single-action help button on context card ──
            if cb_data == "helpme":
                await self._answer(cb_id, "")
                handler = getattr(self.channel, "_handle_help", None)
                if handler:
                    await handler(chat_id=chat_id)
                return

            # ── Process killer confirmation (kill_confirm:* / kill_cancel) ──
            if cb_data == "kill_cancel":
                await self._answer(cb_id, _i18n.t("drafts.toast.cancelled"))
                # The old branch edited the text and left `reply_markup` alone, so the
                # "🛑 Kill N" button survived the cancel and a second press killed later.
                # An empty keyboard is the only payload that removes it.
                try:
                    from navig.telegram import kill_card

                    await kill_card.cancel(self.channel, chat_id, message_id)
                except Exception:  # noqa: BLE001 — a cancel must never raise
                    try:
                        await self.channel._api_call(
                            "editMessageText",
                            {
                                "chat_id": chat_id,
                                "message_id": message_id,
                                "text": _i18n.t("tg.kb.kill_cancelled"),
                                "parse_mode": "HTML",
                                "reply_markup": {"inline_keyboard": []},
                            },
                        )
                    except Exception:
                        pass
                return
            if cb_data.startswith("kill_confirm:"):
                await self._answer(cb_id, _i18n.t("tg.kbd.killing"))
                handler = getattr(self.channel, "_handle_kill_confirm_callback", None)
                if handler:
                    await handler(chat_id, user_id, cb_data, message_id)
                return

            # ── TikTok (tk:dl / tk:an) — download or AI-analyse a shared link ──
            if cb_data.startswith("tk:"):
                await self._answer(cb_id, _i18n.t("tg.kbd.working"))
                # The card replies to the user's message, so Telegram hands us
                # that original text right here. Pass it: the handler's other
                # route is a catalog lookup, which is absent when the operator
                # has telegram.catalog.enabled off — the buttons must not
                # depend on an unrelated subsystem being switched on.
                _src = message.get("reply_to_message") or {}
                # A card that lives in a business chat carries the connection
                # id — the tap's sends (video/analyse/transcript/errors) must
                # go back AS the business account, or Telegram rejects them
                # the same way it rejected cards before this existed.
                _bcid = message.get("business_connection_id")

                async def _run_tiktok_tap() -> None:
                    try:
                        from navig.telegram import tiktok_actions as _tt

                        _tk_ch = self.channel
                        if _bcid:
                            from navig.telegram.business import BusinessSender

                            _tk_ch = BusinessSender(self.channel, _bcid)
                        await _tt.handle_callback(
                            _tk_ch,
                            cb_data,
                            chat_id,
                            message_id,
                            user_id,
                            source_text=_src.get("text") or _src.get("caption") or "",
                        )
                    except Exception as _tk_exc:  # noqa: BLE001
                        # WARNING with traceback, not debug: this catch swallowed
                        # the owner's live ⬇️ tap with zero visible trace
                        # (gateway.log, 2026-10-20) — the failure class this
                        # whole log block exists to end.
                        logger.warning("tiktok callback failed: %s", _tk_exc, exc_info=True)

                # Off the update loop. Long polling awaits each update in turn, so
                # an inline worker (a download runs for tens of seconds) stalled the
                # whole bot AND queued a second tap until the first had released its
                # in-flight slot — the duplicate download the slot exists to stop.
                from navig.core.background import spawn

                spawn(_run_tiktok_tap(), name="tiktok-callback")
                return

            # ── Extensions card (xt:*) — switch bot features on and off ──
            if cb_data.startswith("xt:"):
                try:
                    from navig.telegram import extension_actions as _xt

                    toast = await _xt.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _xt_exc:  # noqa: BLE001
                    logger.warning("extensions callback error: %s", _xt_exc)
                    toast = _i18n.t("tg.kbd.nothing_changed")
                # Answered AFTER the write: the toast is the only confirmation
                # the tap landed, so it must report what actually happened.
                await self._answer(cb_id, toast)
                return

            # ── Habit check-in card (hb:*) — one tap per habit, no typing ──
            if cb_data.startswith("hb:"):
                try:
                    from navig.telegram import chat_tidy as _tidy
                    from navig.telegram import habit_actions as _hb

                    with _tidy.routine("habit_card"):
                        toast = await _hb.handle_callback(
                            self.channel, cb_data, chat_id, message_id, user_id
                        )
                except Exception as _hb_exc:  # noqa: BLE001
                    logger.warning("habit check-in callback error: %s", _hb_exc)
                    toast = "⚠️ Ошибка чек-ина"
                # Answered AFTER the write, not before: the toast is the only
                # confirmation the tap landed, so it must report what happened.
                await self._answer(cb_id, toast)
                return

            # ── Body check-in card (bm:*) — mood, sleep, treatment ──
            if cb_data.startswith("bm:"):
                try:
                    from navig.telegram import body_actions as _bm
                    from navig.telegram import chat_tidy as _tidy

                    with _tidy.routine("body"):
                        toast = await _bm.handle_callback(
                            self.channel, cb_data, chat_id, message_id, user_id
                        )
                except Exception as _bm_exc:  # noqa: BLE001
                    logger.warning("body check-in callback error: %s", _bm_exc)
                    toast = "⚠️"
                # Answered AFTER the write, for the same reason as hb: above.
                await self._answer(cb_id, toast)
                return

            # ── Check-ins (ci:*) — pills and water: taken / skip / snooze / +1 ──
            if cb_data.startswith("ci:"):
                try:
                    from navig.checkins import engine as _ci

                    toast = await _ci.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _ci_exc:  # noqa: BLE001
                    logger.warning("check-in callback error: %s", _ci_exc)
                    toast = "⚠️"
                # Answered AFTER the write, for the same reason as hb: above.
                await self._answer(cb_id, toast)
                return

            # ── Help Encyclopedia navigation (help:*) ──
            if cb_data.startswith("help:"):
                await self._answer(cb_id, "")
                handler = getattr(self.channel, "_handle_help_callback", None)
                if handler:
                    await handler(cb_data, chat_id, message_id)
                return

            if cb_data.startswith("nav:"):
                await self._handle_navigation_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Model switcher callbacks (ms_*) — no store needed ──
            if cb_data.startswith("task:"):
                await self._handle_task_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Card navigator callbacks (card:*) ──
            if cb_data.startswith("card:"):
                try:
                    from navig.gateway.channels.telegram_navigator import handle_card_callback

                    await handle_card_callback(self.channel, callback_query, self.store)
                except Exception as _nav_err:
                    logger.warning(
                        "Card navigator callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _nav_err,
                    )
                    await self._answer(cb_id, _i18n.t("tg.kbd.card_error"))
                return

            # ── Refiner callbacks (rfn:*) ──
            if cb_data.startswith("rfn:"):
                try:
                    from navig.gateway.channels.telegram_refiner import handle_rfn_callback

                    await handle_rfn_callback(self.channel, callback_query, self.store)
                except Exception as _rfn_err:
                    logger.warning(
                        "Refiner callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _rfn_err,
                    )
                    await self._answer(cb_id, _i18n.t("tg.kbd.refine_error"))
                return

            # Placed beside `card:`/`rfn:` because all three belong to the `writing`
            # extension. It MUST stay above the `self.store.get(cb_data)` fallback
            # below -- that lookup is what swallowed every `fmt:` tap into
            # "Button expired" for the whole life of the /format settings card.
            # Above the `self.store.get(cb_data)` fallback, like every other
            # prefix branch: that lookup answers "Button expired" for anything it
            # does not recognise, which is how a whole card can go dead silently.
            # Deletion digest: "Show N" / "Quiet". Above the store fallback like
            # every other prefix branch — that lookup answers "Button expired" for
            # anything it does not recognise, which is how a whole card goes dead.
            # Business-chat reminder: "✖ Cancel" on the confirmation, "+1 h" /
            # "+1 day" / "✖ Stop" on the reminder itself.
            if cb_data.startswith("bzr:"):
                toast = ""
                try:
                    from navig.telegram import biz_reminders

                    toast = await biz_reminders.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _bzr_err:
                    logger.warning(
                        "Business reminder callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _bzr_err,
                    )
                    toast = _i18n.t("tg.kbd.reminder_error")
                await self._answer(cb_id, toast or _i18n.t("pim.toast.done"))
                return
            # Heartbeat "key rejected / model retired" alert → "🔁 Switch to a
            # working model". Prefix mirrors heartbeat.alert_text.REPAIR_CALLBACK_PREFIX
            # (pinned by tests/regression/test_health_alert_repair_button.py).
            if cb_data.startswith("hbfix:"):
                # A second tap while the probes run (webhook) or just after (polling)
                # would see the freshly written model as "the current primary", skip
                # it as a candidate and switch the mode AGAIN — so one run per request.
                async with self._single_flight(
                    ("hbfix", chat_id, message_id, cb_data)
                ) as may_run:
                    if not may_run:
                        await self._answer(cb_id, _i18n.t("tg.kbd.already_working"))
                        return
                    await self._handle_mode_repair(cb_id, cb_data, chat_id, message_id)
                return
            # Same alert → "🔑 How to fix": the steps for each failing provider.
            if cb_data.startswith("hbhow:"):
                from navig.heartbeat.alert_text import howto_text

                await self._answer(cb_id, "")
                await self.channel.send_message(chat_id, howto_text(cb_data), parse_mode="HTML")
                return
            # Same alert → "🔄 Check again": re-probe the listed modes. Edits the
            # alert's buttons away once everything answers, so a fixed alert stops
            # offering fixes.
            if cb_data.startswith("hbchk:"):
                from navig.core.i18n import t as _t
                from navig.heartbeat.alert_text import recheck_text

                toast = _t("heartbeat.recheck.toast")
                await self._answer(cb_id, "" if toast == "heartbeat.recheck.toast" else toast)
                try:
                    import asyncio as _aio

                    from navig.llm.liveness import probe_modes

                    modes = [m for m in cb_data[len("hbchk:") :].split(",") if m]
                    results = await _aio.to_thread(probe_modes, modes)
                    reply, all_ok = recheck_text(results)
                except Exception as _hc_err:  # noqa: BLE001
                    logger.warning("health re-check callback error: %s", _hc_err)
                    reply, all_ok = f"⚠️ {html.escape(str(_hc_err))}", False
                if all_ok and message_id:
                    await self.channel.edit_message_reply_markup(chat_id, message_id, None)
                await self.channel.send_message(chat_id, reply, parse_mode="HTML")
                return
            if cb_data.startswith("tgdel:"):
                # Own-account deletion alert (navig/telegram/user_deletions.py).
                toast = ""
                try:
                    from navig.telegram import user_deletions

                    toast = await user_deletions.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _td_err:
                    logger.warning(
                        "Own deletion alert callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _td_err,
                    )
                    toast = _i18n.t("tg.kbd.deletion_error")
                await self._answer(cb_id, toast or _i18n.t("pim.toast.done"))
                return
            if cb_data.startswith("bizdel:"):
                toast = ""
                try:
                    from navig.telegram import deletions

                    toast = await deletions.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _bd_err:
                    logger.warning(
                        "Deletion digest callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _bd_err,
                    )
                    toast = _i18n.t("tg.kbd.deletion_error")
                await self._answer(cb_id, toast or _i18n.t("pim.toast.done"))
                return

            if cb_data.startswith("eng:"):
                # Engine control buttons from /doctor: heal, re-check, restart.
                toast = ""
                try:
                    from navig.telegram import engine_actions

                    toast = await engine_actions.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _eng_err:
                    logger.warning("Engine callback error: chat_id=%s err=%s", chat_id, _eng_err)
                    toast = _i18n.t("tg.kbd.cant_apply")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("osr:"):
                # A new device signed in to this computer's navig.run account and
                # waits for the owner (Allow / Deny).
                toast = ""
                try:
                    from navig.telegram import os_access_actions

                    toast = await os_access_actions.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _osr_err:
                    logger.warning(
                        "New-device callback error: chat_id=%s err=%s", chat_id, _osr_err
                    )
                    toast = _i18n.t("tg.kbd.cant_apply")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("td:"):
                toast = ""
                try:
                    from navig.telegram import todo_actions

                    toast = await todo_actions.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _td_err:
                    logger.warning(
                        "Todo callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _td_err,
                    )
                    toast = _i18n.t("tg.kbd.todo_error")
                # Answered AFTER the write, so the toast confirms something landed.
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("ag:"):
                toast = ""
                try:
                    from navig.telegram import agenda_actions

                    toast = await agenda_actions.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _ag_err:
                    logger.warning(
                        "Agenda callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _ag_err,
                    )
                    toast = _i18n.t("tg.kbd.agenda_error")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("rv:"):
                toast = ""
                try:
                    from navig.telegram import reminders_view

                    toast = await reminders_view.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _rv_err:
                    logger.warning(
                        "Reminders callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _rv_err,
                    )
                    toast = _i18n.t("tg.kbd.reminders_error")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("nt:"):
                # The DNS and SSL cards re-run their own probe, so a record that
                # changed five minutes ago is one press from current, in place.
                toast = ""
                try:
                    from navig.telegram import nettools_card as _nt

                    _parsed = _nt.parse_callback(cb_data)
                    if _parsed is None:
                        toast = _i18n.t("tg.kbd.net_unknown")
                    else:
                        _kind, _domain, _port = _parsed
                        _addr = _domain if _port == 443 else f"{_domain}:{_port}"
                        if _kind == "dns":
                            await self.channel._handle_dns(
                                chat_id, user_id, text=f"/dns {_domain}", message_id=message_id
                            )
                            toast = _i18n.t("tg.kbd.reread", target=_domain)[:64]
                        else:
                            await self.channel._handle_ssl(
                                chat_id, user_id, text=f"/ssl {_addr}", message_id=message_id
                            )
                            toast = _i18n.t("tg.kbd.reread", target=_addr)[:64]
                except Exception as _nt_err:
                    logger.warning(
                        "Network card callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _nt_err,
                    )
                    toast = _i18n.t("tg.kbd.net_failed")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("cli:"):
                # A command card re-runs itself: the answer replaces the card it came
                # from, so a check the operator repeats does not stack up in the chat.
                toast = ""
                try:
                    from navig.telegram import cli_card as _cli_card

                    _parsed = _cli_card.parse_callback(cb_data)
                    if _parsed is None:
                        toast = _i18n.t("tg.kbd.cmd_unknown")
                    else:
                        _action, _command = _parsed
                        if _action in {"run", "explain"}:
                            await self.channel._handle_cli_command(
                                chat_id,
                                user_id,
                                {"chat_id": chat_id, "user_id": user_id},
                                _command,
                                message_id=message_id,
                                explain=_action == "explain",
                            )
                            toast = (
                                _i18n.t("tg.kbd.ran_cmd", command=_command)
                                if _action == "run"
                                else _i18n.t("tg.kbd.explained")
                            )[:64]
                        elif _action == "close":
                            await self.channel._api_call(
                                "deleteMessage",
                                {"chat_id": chat_id, "message_id": message_id},
                            )
                            toast = _i18n.t("tg.kbd.closed")
                        else:
                            toast = _i18n.t("tg.kbd.cmd_unknown")
                except Exception as _cli_err:
                    logger.warning(
                        "CLI card callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _cli_err,
                    )
                    toast = _i18n.t("tg.kbd.cmd_failed")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("hm:"):
                toast = ""
                try:
                    from navig.telegram import menu_card

                    toast = await menu_card.handle_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _hm_err:
                    logger.warning(
                        "Menu callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _hm_err,
                    )
                    toast = _i18n.t("tg.kbd.menu_error")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("wh:"):
                # A WHOIS card re-reads its own domain and redraws itself, so a
                # stale record is one press away from current without a new message.
                toast = ""
                try:
                    from navig.telegram import whois_card as _whois_card

                    _domain = _whois_card.parse_refresh(cb_data)
                    if not _domain:
                        toast = _i18n.t("tg.kbd.whois_unknown")
                    else:
                        await self.channel._handle_whois(
                            chat_id,
                            user_id,
                            text=f"/whois {_domain}",
                            message_id=message_id,
                        )
                        toast = _i18n.t("tg.kbd.reread", target=_domain)
                except Exception as _wh_err:
                    logger.warning(
                        "WHOIS callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _wh_err,
                    )
                    toast = _i18n.t("tg.kbd.whois_failed")
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("fmt:"):
                toast = ""
                try:
                    from navig.gateway.channels.telegram_formatter import (
                        handle_fmt_callback,
                    )

                    toast = await handle_fmt_callback(
                        self.channel, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _fmt_err:
                    logger.warning(
                        "Formatter callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _fmt_err,
                    )
                    toast = _i18n.t("tg.kbd.formatter_error")
                # Answered AFTER the write: the toast is the only confirmation the
                # operator gets that a preference actually landed.
                await self._answer(cb_id, toast)
                return

            if cb_data.startswith("ms_"):
                await self._handle_model_switch(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Provider model picker callbacks (pmv_*/pms_*) — no store needed ──
            if cb_data.startswith("pmv_") or cb_data.startswith("pms_"):
                await self._handle_provider_model_callback(
                    cb_id, cb_data, chat_id, message_id, user_id
                )
                return

            # ── Provider hub callbacks (prov_*) — no store needed ──
            if cb_data.startswith("prov_"):
                await self._handle_provider_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Messengers hub callbacks (msg:*) — no store needed ──
            if cb_data.startswith("msg:") or cb_data == "open_messengers":
                # Confirm-first send drafts: "✅ Send" / "✖ Cancel" on the card that
                # "send an sms to …" produces. The ONLY path that sends that draft.
                if cb_data.startswith(("msg:sd:", "msg:sx:")):
                    toast = ""
                    try:
                        from navig.telegram import send_drafts

                        toast = await send_drafts.handle_callback(
                            self.channel, cb_data, chat_id, message_id, user_id
                        )
                    except Exception as _sd_err:
                        logger.warning("send draft callback error: %s", _sd_err)
                        toast = _i18n.t("tg.kbd.cant_handle")
                    await self._answer(cb_id, toast or _i18n.t("pim.toast.done"))
                    return
                if cb_data == "open_messengers":
                    # Redirect to messengers hub (may replace the providers message)
                    cb_data_rerouted = "msg:refresh"
                    try:
                        import functools

                        from navig.gateway.channels.telegram_messengers_mixin import (
                            TelegramMessengersMixin,
                        )

                        handler = functools.partial(
                            TelegramMessengersMixin._handle_messengers_callback, self.channel
                        )
                        await handler(
                            cb_id=cb_id,
                            cb_data=cb_data_rerouted,
                            chat_id=chat_id,
                            message_id=message_id,
                            user_id=user_id,
                        )
                    except Exception as _msgr_err:
                        logger.debug("open_messengers delegation error: %s", _msgr_err)
                        await self._answer(cb_id, "")
                        try:
                            from navig.gateway.channels.telegram_messengers_mixin import (
                                TelegramMessengersMixin,
                            )

                            await TelegramMessengersMixin._handle_messengers(
                                self.channel, chat_id, user_id, message_id
                            )
                        except Exception as _fb_err:
                            logger.debug("open_messengers fallback error: %s", _fb_err)
                else:
                    try:
                        import functools

                        from navig.gateway.channels.telegram_messengers_mixin import (
                            TelegramMessengersMixin,
                        )

                        handler = functools.partial(
                            TelegramMessengersMixin._handle_messengers_callback, self.channel
                        )
                        await handler(
                            cb_id=cb_id,
                            cb_data=cb_data,
                            chat_id=chat_id,
                            message_id=message_id,
                            user_id=user_id,
                        )
                    except Exception as _msgr_err:
                        logger.debug("msg: callback error: %s", _msgr_err)
                        await self._answer(cb_id, _i18n.t("tg.kbd.messenger_unavail"))
                return

            # ── Models flow callbacks (mdl_*) — no store needed ──
            if cb_data.startswith("mdl_"):
                await self._handle_models_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── AI tier picker callbacks (aitier_* / ai_close) — no store needed ──
            if cb_data.startswith("aitier_") or cb_data == "ai_close":
                await self._handle_ai_tier_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Settings callbacks (st_*) — no store needed ──
            if cb_data.startswith("st_"):
                await self._handle_settings_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Debug callbacks (dbg_*) — no store needed ──
            if cb_data.startswith("dbg_"):
                await self._handle_debug_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Trace action buttons (trace_*) — no store needed ──
            if cb_data.startswith("trace_"):
                await self._handle_trace_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Heard action cards (heard_*) — no store needed ──
            if cb_data.startswith("heard_"):
                await self._handle_heard_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── NL confirm/cancel callbacks (nl_*) — no store needed ──
            if cb_data.startswith("nl_"):
                handler = getattr(self.channel, "_handle_nl_callback", None)
                if handler:
                    await handler(cb_id, cb_data, chat_id, user_id)
                else:
                    await self._answer(cb_id, _i18n.t("tg.kbd.action_unavail"))
                return

            # ── Setup-fix callbacks from /status (stfix:*) — no store needed ──
            if cb_data.startswith("stfix:"):
                handler = getattr(self.channel, "_handle_status_fix_callback", None)
                if handler:
                    await handler(cb_id, cb_data, chat_id, user_id)
                else:
                    await self._answer(cb_id, _i18n.t("tg.kbd.setupfix_unavail"))
                return

            # ── Hybrid routing callbacks (hyb_*) — provider control surface ──
            if cb_data.startswith("hyb_"):
                await self._handle_hybrid_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Vision picker callbacks (vis_*) — provider control surface ──
            if cb_data.startswith("vis_"):
                await self._handle_vision_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Provider utility callbacks (pu_*) — provider control surface ──
            if cb_data.startswith("pu_"):
                await self._handle_provider_utility_callback(
                    cb_id, cb_data, chat_id, message_id, user_id
                )
                return

            # ── Audio deep menu (audio:*) — no store needed ──
            if cb_data.startswith("audio:"):
                try:
                    from navig.gateway.channels.audio_menu import handle_audio_callback

                    await handle_audio_callback(
                        self.channel, cb_id, cb_data, chat_id, message_id, user_id
                    )
                except Exception as _amc_err:
                    logger.warning(
                        "Audio menu callback error: chat_id=%s callback=%s err=%s",
                        chat_id,
                        cb_data,
                        _amc_err,
                    )
                    await self._answer(cb_id, _i18n.t("tg.kbd.audio_menu_error"))
                return

            # ── Audio file action buttons (audmsg:*) — no store needed ──
            if cb_data.startswith("audmsg:"):
                await self._handle_audio_file_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Evening summary action buttons (eve:*) — no store needed ──
            if cb_data.startswith("eve:"):
                await self._handle_evening_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Reminder ping buttons (rem:{done|snooze}:{id}) ──
            if cb_data.startswith("rem:"):
                await self._handle_reminder_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Morning briefing action buttons (morn:*) — no store needed ──
            if cb_data.startswith("morn:"):
                await self._handle_morning_callback(cb_id, cb_data, chat_id, message_id, user_id)
                return

            # ── Ask this (follow-up question routed as new user message) ──
            if cb_data.startswith(_FOLLOWUP_CB_PREFIX):
                await self._handle_ask_followup_callback(
                    cb_id=cb_id,
                    chat_id=chat_id,
                    user_id=user_id,
                    followup_key=_FOLLOWUP_STORE_PREFIX + cb_data[len(_FOLLOWUP_CB_PREFIX) :],
                )
                return

            # ── Read-site (wf:<key>) — web_fetch a result URL and summarize it ──
            if cb_data.startswith(_WEBFETCH_CB_PREFIX):
                await self._handle_webfetch_callback(
                    cb_id=cb_id,
                    chat_id=chat_id,
                    user_id=user_id,
                    url_key=_WEBFETCH_STORE_PREFIX + cb_data[len(_WEBFETCH_CB_PREFIX) :],
                )
                return

            entry = self.store.get(cb_data)
            if not entry:
                await self._answer(cb_id, _i18n.t("tg.kbd.button_expired"))
                return

            action = entry.action
            logger.info("Callback: action=%s user=%s", action, user_id)

            # ── Feedback (acknowledge only) ──
            if action == "fb_up":
                await self._answer(cb_id, _i18n.t("tg.kbd.thanks"))
                return
            if action == "fb_down":
                await self._answer(cb_id, _i18n.t("tg.kbd.noted"))
                return

            # ── Approval actions ──
            if action == "approve":
                # AUDIT DECISION:
                # Is this the correct implementation? Yes — delegate to channel-level approval
                # responder that enforces request ownership and channel checks.
                # Does it break any existing callers? No — if no responder is configured, we
                # return a clear unavailability message instead of silently succeeding.
                # Is there a simpler alternative? Yes, but acknowledging without routing is unsafe.
                success, message = await self._handle_approval_action(
                    entry=entry,
                    user_id=user_id,
                    approved=True,
                )
                await self._answer(cb_id, message)
                await self._strike_resolved_approval(success, chat_id, message_id)
                return
            if action == "alternative":
                await self._answer(cb_id, _i18n.t("tg.kbd.using_alt"))
                return
            if action == "cancel":
                success, message = await self._handle_approval_action(
                    entry=entry,
                    user_id=user_id,
                    approved=False,
                )
                await self._answer(cb_id, message)
                await self._strike_resolved_approval(success, chat_id, message_id)
                return

            # ── Copy code ──
            if action == "copy_code":
                code_blocks = _CODE_BLOCK.findall(entry.ai_response)
                if code_blocks:
                    code_text = "\n\n".join(block.strip("`").strip() for block in code_blocks)
                    await self._answer(cb_id, _i18n.t("tg.kbd.code_extracted"))
                    await self.channel.send_message(
                        chat_id, f"<pre>{html.escape(code_text[:3900])}</pre>", parse_mode="HTML"
                    )
                else:
                    await self._answer(cb_id, _i18n.t("tg.kbd.no_code"))
                return

            # ── Go Deeper — AI expansion + follow-up question button ──
            if action == "dig_deeper":
                await self._handle_dig_deeper_callback(
                    cb_id=cb_id,
                    chat_id=chat_id,
                    user_id=user_id,
                    cb_key=cb_data,
                    entry=entry,
                )
                return

            # ── Fresh Ideas — regenerate explore buttons in-place (no message edit) ──
            if action == "new_ideas":
                await self._handle_new_ideas_callback(
                    cb_id=cb_id,
                    chat_id=chat_id,
                    message_id=message_id,
                    user_id=user_id,
                    entry=entry,
                )
                return

            # ── AI-routed actions ──
            prompt_template = _ACTION_PROMPTS.get(action)
            if prompt_template:
                try:
                    await self._answer(cb_id, _i18n.t("tg.kbd.working_on_it"))
                    typing_task = asyncio.create_task(self.channel._keep_typing(chat_id))
                    try:
                        prompt = prompt_template.format(
                            user_message=entry.user_message,
                            ai_response=entry.ai_response[:2500],
                            ai_response_short=entry.ai_response[:500],
                        )
                        response = await self._get_ai_response(prompt, user_id)
                        if response:
                            builder = ResponseKeyboardBuilder(self.store)
                            keyboard = builder.build(
                                ai_response=response,
                                user_message=entry.user_message,
                                message_id=message_id,
                            )
                            await self.channel.send_message(chat_id, response, keyboard=keyboard)
                        else:
                            await self.channel.send_message(chat_id, _i18n.t("tg.kbd.no_response"))
                    finally:
                        typing_task.cancel()
                        try:
                            await typing_task
                        except asyncio.CancelledError as exc:
                            logger.debug("Exception suppressed (typing task cancelled): %s", exc)
                except Exception:
                    raise
                return

            # ── Auto-Heal action buttons (heal_*) ───────────────────────────────────
            if action.startswith("heal_"):
                mixin = self.channel
                if hasattr(mixin, "_dispatch_heal_callback"):
                    await mixin._dispatch_heal_callback(
                        action=action,
                        cb_key=cb_data,
                        chat_id=chat_id,
                        user_id=user_id,
                        cb_id=cb_id,
                    )
                else:
                    await self._answer(cb_id, _i18n.t("tg.kbd.autoheal_unavail"))
                return

            await self._answer(cb_id, _i18n.t("engine.toast.unknown"))
        except Exception as exc:
            logger.exception(
                "Callback handling failed: chat_id=%s callback=%s err=%s", chat_id, cb_data, exc
            )
            await self._show_callback_error_screen(chat_id, message_id, cb_data)
            await self._answer(cb_id, _i18n.t("tg.kbd.failed_retry"))
        finally:
            if cb_id and cb_id not in self._answered_callback_ids:
                await self._answer(cb_id, "")
            logger.debug(
                "callback_ack chat_id=%s callback=%s answered=%s",
                chat_id,
                cb_data,
                cb_id in self._answered_callback_ids,
            )
            self._answered_callback_ids.discard(cb_id)

    async def _show_callback_error_screen(
        self, chat_id: int, message_id: int, cb_data: str
    ) -> None:
        if not message_id:
            await self.channel.send_message(
                chat_id,
                _i18n.t("tg.kb.error_use_start"),
                parse_mode=None,
            )
            return
        await self.channel._api_call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": _i18n.t("tg.kb.error_return_home"),
                "reply_markup": {
                    "inline_keyboard": [
                        [{"text": _i18n.t("tg.kb.home"), "callback_data": "nav:home"}],
                    ]
                },
            },
        )

    async def _handle_task_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle task:* callbacks safely, delegating when channel-level handler exists."""
        handler = getattr(self.channel, "_handle_task_callback", None)
        if handler:
            await handler(cb_id, cb_data, chat_id, message_id, user_id)
            return

        task_views = getattr(self.channel, "task_views", None)
        if not isinstance(task_views, dict) or not message_id:
            await self._answer(cb_id, _i18n.t("tg.kbd.task_expired"))
            return

        view = task_views.get(message_id)
        if view is None:
            await self._answer(cb_id, _i18n.t("tg.kbd.task_expired"))
            return

        action = cb_data.split(":", 1)[1] if ":" in cb_data else ""

        from navig.gateway.channels.task_card import StepState, update_task_card

        if action == "toggle_details":
            view.expanded = not bool(getattr(view, "expanded", True))
            await update_task_card(self.channel, chat_id, view, force=True)
            await self._answer(cb_id, "")
            return

        if action == "toggle_pause":
            if bool(getattr(view, "done", False)):
                await self._answer(cb_id, _i18n.t("tg.kbd.task_done"))
                return

            view.running = not bool(getattr(view, "running", True))
            active = getattr(view, "active_step", None)
            if active is not None:
                if view.running and getattr(active, "state", None) == StepState.PAUSED:
                    active.state = StepState.ACTIVE
                elif (not view.running) and getattr(active, "state", None) == StepState.ACTIVE:
                    active.state = StepState.PAUSED

            view.recompute_percent()
            await update_task_card(self.channel, chat_id, view, force=True)
            await self._answer(
                cb_id, _i18n.t("tg.kbd.resumed") if view.running else _i18n.t("tg.kbd.paused")
            )
            return

        if action == "stop":
            if bool(getattr(view, "done", False)):
                await self._answer(cb_id, _i18n.t("tg.kbd.task_done"))
                return

            view.running = False
            view.done = True
            active = getattr(view, "active_step", None)
            if active is not None and getattr(active, "state", None) == StepState.ACTIVE:
                active.state = StepState.FAILED
                active.detail = _i18n.t("tg.kbd.stopped_by_user")
            view.recompute_percent()
            await update_task_card(self.channel, chat_id, view, force=True)
            await self._answer(cb_id, _i18n.t("tg.kbd.stopped"))
            return

        if action == "refresh":
            await update_task_card(self.channel, chat_id, view, force=True)
            await self._answer(cb_id, _i18n.t("tg.kbd.refreshed"))
            return

        await self._answer(cb_id, _i18n.t("tg.kbd.task_unknown"))

    async def _handle_navigation_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        parts = cb_data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        target = parts[2] if len(parts) > 2 else ""

        if action == "open" and target:
            await self._answer(cb_id, "")
            nav = getattr(self.channel, "navigateTo", None)
            if nav:
                await nav(
                    chat_id=chat_id,
                    screen=target,
                    user_id=user_id,
                    message_id=message_id,
                )
            return

        if action == "back":
            await self._answer(cb_id, "")
            back = getattr(self.channel, "navigateBack", None)
            if back:
                await back(chat_id=chat_id, user_id=user_id, message_id=message_id)
            return

        if action in {"home", "cancel"}:
            await self._answer(cb_id, "")
            # Main menu has been replaced by the context card — delegate to /start.
            start_handler = getattr(self.channel, "_handle_start", None)
            if start_handler:
                await start_handler(chat_id=chat_id, username="", user_id=user_id)
            return

        if action == "providers":
            await self._answer(cb_id, "")
            await self.channel._handle_providers(chat_id, user_id, message_id=message_id)
            return

        if action == "models":
            await self._answer(cb_id, "")
            await self.channel._handle_models_command(chat_id, user_id, message_id=message_id)
            return

        if action in {"brain", "genesis", "self"}:
            # Detail cards behind the /status buttons. Each one reads its own artifact
            # (Brain-unify lease / Genesis identity / self-aware receipts) and falls back
            # to the session card if the channel has no detail handler.
            await self._answer(cb_id, "")
            detail = getattr(self.channel, "_handle_status_detail", None)
            if detail is not None:
                await detail(
                    chat_id=chat_id,
                    user_id=user_id,
                    kind=action,
                    message_id=message_id,
                )
            else:
                await self.channel._handle_status(chat_id, user_id, message_id)
            return

        if action == "space" and target:
            await self._answer(cb_id, _i18n.t("tg.main.switched_to", name=target))
            try:
                import functools as _ft

                from navig.gateway.channels.telegram_commands import TelegramCommandsMixin

                await _ft.partial(TelegramCommandsMixin._handle_space, self.channel)(
                    chat_id=chat_id, user_id=user_id, text=f"/space {target}"
                )
            except Exception as _sp_exc:
                logger.warning("nav:space callback error: %s", _sp_exc)
            return

        if action == "cmd" and target:
            # `nav:cmd:/plans` runs exactly what typing /plans runs -- the same gate and
            # the same registry dispatch. It used to look the command up with
            # `_match_cli_command` (which returns a CLI string, never an entry with a
            # `.handler`) and then fall back to `_handle_cli_command` with keyword names
            # that function does not take, so every Plans/Spaces/Add Another button on
            # the /plans, /plan, /space and /spaces cards died in a logged TypeError.
            await self._answer(cb_id, "")
            from navig.gateway.channels.telegram_commands import bare_command

            command = target if target.startswith("/") else f"/{target}"
            if await self.channel._reject_switched_off_command(chat_id, bare_command(command)):
                return
            handled = await self.channel._dispatch_registry_command(
                chat_id=chat_id,
                user_id=user_id,
                text=command,
                metadata={},
                is_group=chat_id < 0,
            )
            if not handled:
                logger.warning("nav:cmd button names no registry command: %r", target)
                await self.channel.send_message(
                    chat_id, _i18n.t("tg.kb.cmd_unavailable", command=command), parse_mode=None
                )
            return

        await self._answer(cb_id, _i18n.t("tg.kbd.nav_unknown"))

    async def _answer(self, callback_id: str, text: str, show_alert: bool = False) -> None:
        if not callback_id:
            return
        if callback_id in self._answered_callback_ids:
            return
        result = await self.channel._api_call(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_id,
                "text": text,
                "show_alert": show_alert,
            },
        )
        if result is not None:
            self._answered_callback_ids.add(callback_id)

    async def _strike_resolved_approval(
        self, success: bool, chat_id: int | None, message_id: int | None
    ) -> None:
        """Remove a resolved approval card's buttons — best effort.

        A card that keeps its Approve/Deny buttons after the decision invites a
        re-tap: the manager no longer knows the id, so the second tap is
        reported as a bogus "answered too late" incident even though the first
        tap worked (incident 2026-10-13). Same house pattern as the
        task-completion strikes in ``handle``. Never raises — the decision
        itself already applied.
        """
        if not success or not chat_id or not message_id:
            return
        try:
            await self.channel.edit_message_reply_markup(chat_id, message_id, None)
        except Exception as e:  # noqa: BLE001 — a >48h-old message or an edit race
            logger.debug("Could not strike approval card: %s", e)

    async def _handle_approval_action(
        self,
        entry: CallbackEntry,
        user_id: int | None,
        approved: bool,
    ) -> tuple[bool, str]:
        """Route Telegram approval callbacks through channel-level approval responder."""
        if not user_id:
            return False, _i18n.t("tg.kbd.missing_user")

        responder = getattr(self.channel, "on_approval_response", None)
        if not responder:
            return False, _i18n.t("tg.kbd.approval_unavail")

        request_id = ""
        if isinstance(entry.extra, dict):
            request_id = str(entry.extra.get("request_id", "")).strip()

        try:
            success, message = await responder(
                int(user_id),
                approved,
                request_id or None,
            )
            if success:
                return True, message
            if approved:
                return False, message or _i18n.t("tg.kbd.approval_incomplete")
            # Deny/cancel should stay user-friendly when there is no pending request.
            return False, message or _i18n.t("tg.kbd.cancelled_x")
        except Exception as e:
            logger.error("Approval callback failed: %s", e)
            if approved:
                return False, _i18n.t("tg.kbd.approval_unavail")
            return False, _i18n.t("tg.kbd.cancelled_x")

    async def _handle_model_switch(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle model switcher inline buttons (ms_tier_*, ms_info)."""
        tier_map = {
            "ms_tier_small": ("small", "tg.kbd.tier_small_fast"),
            "ms_tier_big": ("big", "tg.kbd.tier_large_smart"),
            "ms_tier_coder": ("coder_big", "tg.kbd.tier_coding"),
            "ms_tier_auto": ("", "tg.kbd.tier_auto_heur"),
        }

        if cb_data in tier_map:
            tier, label = tier_map[cb_data]
            # Persist in channel's per-user prefs
            if hasattr(self.channel, "_set_user_tier_pref"):
                self.channel._set_user_tier_pref(chat_id, user_id, tier)
            else:
                if tier:
                    self.channel._user_model_prefs[user_id] = tier
                else:
                    self.channel._user_model_prefs.pop(user_id, None)

            await self._answer(cb_id, _i18n.t("tg.kbd.switched_to_label", label=_i18n.t(label)))

            # Update the original message with refreshed keyboard
            try:
                await self.channel._handle_models_command(
                    chat_id,
                    user_id,
                    message_id=message_id,
                )
            except Exception as _mre:  # noqa: BLE001
                logger.debug("Model tier keyboard refresh failed: %s", _mre)
            return

        if cb_data == "ms_info":
            # Show full routing table
            try:
                from navig.agent.ai_client import get_ai_client

                client = get_ai_client()
                router = client.model_router
                if router and router.is_active:
                    table = router.models_table()
                    await self._answer(cb_id, _i18n.t("tg.kbd.full_table"))
                    await self.channel.send_message(
                        chat_id,
                        f"<pre>{html.escape(table)}</pre>",
                        parse_mode="HTML",
                    )
                else:
                    await self._answer(cb_id, _i18n.t("tg.kbd.routing_inactive"))
            except Exception as exc:
                logger.warning("ms_info routing table failed: %s", exc)
                await self._answer(cb_id, _i18n.t("tg.kbd.routing_unavail"))
            return

        if cb_data in ("ms_providers", "open_providers"):
            await self._answer(cb_id, _i18n.t("tg.kbd.providers_toast"))
            await self.channel._handle_providers(
                chat_id,
                user_id,
                message_id=message_id,
            )
            return

        # ── Provider-force shortcuts (ms_prov_*) — redirect to provider model picker ──
        prov_map = {
            "ms_prov_xai": "xai",
            "ms_prov_openai": "openai",
        }
        if cb_data in prov_map:
            prov_id = prov_map[cb_data]
            await self._answer(cb_id, "")
            await self.channel._show_provider_model_picker(chat_id, prov_id, message_id=message_id)
            return

        await self._answer(cb_id, _i18n.t("tg.kbd.unknown_model_action"))

    async def _handle_ai_tier_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle /ai tier-picker inline buttons (aitier_* / ai_close callbacks)."""
        if cb_data == "ai_close":
            await self._answer(cb_id, _i18n.t("tg.kbd.closed_x"))
            try:
                await self.channel._api_call(
                    "deleteMessage",
                    {"chat_id": chat_id, "message_id": message_id},
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Exception suppressed: %s", exc
                )  # best-effort; failure is non-critical
            return

        # aitier_{key} — key is "auto", "small", "big", or "coder_big"
        tier_raw = cb_data[len("aitier_") :]
        tier_key = "" if tier_raw == "auto" else tier_raw

        if hasattr(self.channel, "_set_user_tier_pref"):
            self.channel._set_user_tier_pref(chat_id, user_id, tier_key)
        else:
            # Fallback: write directly to _user_model_prefs dict
            prefs = getattr(self.channel, "_user_model_prefs", None)
            if prefs is not None:
                if tier_key:
                    prefs[user_id] = tier_key
                else:
                    prefs.pop(user_id, None)

        # Re-render the /ai panel in-place to reflect the selection
        handler = getattr(self.channel, "_handle_ai_command", None)
        if handler:
            try:
                await handler(chat_id=chat_id, user_id=user_id, message_id=message_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Exception suppressed: %s", exc
                )  # best-effort; if edit fails, still ack the tap

        tier_labels = {
            "": "tg.kbd.tier_auto",
            "small": "tg.kb.tier_small",
            "big": "tg.kb.tier_big",
            "coder_big": "tg.kbd.tier_coder",
        }
        label = tier_labels.get(tier_key)
        label = _i18n.t(label) if label else tier_key
        await self._answer(cb_id, _i18n.t("tg.kbd.tier_selected", label=label))

    async def _activate_provider_with_defaults(
        self,
        cb_id: str,
        chat_id: int,
        message_id: int,
        prov_id: str,
        manifest: Any,
    ) -> bool:
        """Resolve models, assign curated tier defaults, update routers, navigate to tier summary.

        Shared by prov_activate_, prov_{id}, and mdl_prov_ callback handlers.
        Provider selection is always persisted immediately regardless of model availability.
        Returns True on success.
        """
        models: list = []
        if hasattr(self.channel, "_resolve_provider_models"):
            try:
                models = await self.channel._resolve_provider_models(prov_id, manifest=manifest)
            except Exception:
                logger.warning("Provider model resolution failed for pms_%s", prov_id)
                models = list(getattr(manifest, "models", []) or [])

        if not models and manifest and getattr(manifest, "tier", "") == "local":
            if prov_id == "llamacpp":
                models = ["llama.cpp/default", "llama3.2"]
            elif prov_id == "ollama":
                models = ["qwen2.5:7b", "phi3.5"]

        defaults = self.channel._select_curated_tier_defaults(prov_id, models)

        # Update hybrid router (best-effort — write regardless of is_active so slots
        # are pre-populated and the tier-summary display can read them back)
        try:
            from navig.agent.ai_client import get_ai_client

            router = get_ai_client().model_router
            if router:
                for tier in ("small", "big", "coder_big"):
                    slot = router.cfg.slot_for_tier(tier)
                    slot.provider = prov_id
                    if defaults.get(tier):
                        slot.model = defaults[tier]
                if hasattr(self.channel, "_persist_hybrid_router_assignments"):
                    self.channel._persist_hybrid_router_assignments(router.cfg)
        except Exception:  # noqa: BLE001
            logger.debug("Hybrid router update skipped for provider=%s", prov_id)

        # Always update LLM Mode Router (primary routing layer) — persists provider immediately
        if hasattr(self.channel, "_update_llm_mode_router"):
            self.channel._update_llm_mode_router(prov_id, defaults)

        prov_emoji = manifest.emoji if manifest else ""
        prov_name = manifest.display_name if manifest else prov_id
        await self._answer(
            cb_id, _i18n.t("tg.kbd.prov_activated", emoji=prov_emoji, name=prov_name)
        )

        try:
            from navig.commands.init import mark_chat_onboarding_step_completed

            mark_chat_onboarding_step_completed("ai-provider")
        except (ImportError, AttributeError, TypeError, ValueError):
            logger.debug("Unable to mark ai-provider onboarding step for %s", prov_id)

        if not models:
            # Provider is saved; no models resolved yet.
            # Distinguish between "no key" (most common) and "key OK but no models".
            _has_api_key = False
            try:
                from navig.agent.model_router import _resolve_provider_api_key
                from navig.config import get_config_manager as _gcm

                _has_api_key = bool(_resolve_provider_api_key(prov_id, _gcm().global_config or {}))
            except Exception:
                pass
            _safe_prov_name = html.escape(prov_name)
            if _has_api_key:
                _warn_msg = _i18n.t("tg.kb.no_models", name=_safe_prov_name)
            else:
                _warn_msg = _i18n.t("tg.kb.api_key_required", name=_safe_prov_name)
            await self.channel.send_message(chat_id, _warn_msg, parse_mode="HTML")
            return True

        await self.channel._show_models_tier_summary(
            chat_id,
            prov_id,
            message_id=message_id,
        )
        return True

    async def _handle_provider_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle provider hub inline buttons (prov_* callbacks)."""
        if cb_data == "prov_close":
            await self._answer(cb_id, _i18n.t("tg.kbd.closed_x"))
            try:
                await self.channel._api_call(
                    "deleteMessage",
                    {"chat_id": chat_id, "message_id": message_id},
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Exception suppressed: %s", exc
                )  # best-effort; failure is non-critical
            return

        if cb_data == "prov_noai":
            if hasattr(self.channel, "_set_one_shot_noai"):
                self.channel._set_one_shot_noai(user_id)
            else:
                self.channel._user_model_prefs[user_id] = "noai"
            await self._answer(cb_id, _i18n.t("tg.kbd.raw_armed"))
            await self.channel._handle_providers(chat_id, user_id, message_id=message_id)
            return

        if cb_data == "prov_bridge":
            online, url = await self.channel._probe_bridge_grid()
            if online:
                await self._answer(cb_id, _i18n.t("tg.kbd.bridge_active"))
                await self.channel._show_models_tier_summary(
                    chat_id, "bridge_copilot", message_id=message_id
                )
            else:
                await self._answer(
                    cb_id, _i18n.t("tg.kbd.bridge_offline_url", url=url), show_alert=True
                )
            return

        if cb_data == "prov_bridge_offline":
            await self._answer(
                cb_id,
                _i18n.t("tg.kbd.bridge_offline"),
                show_alert=True,
            )
            return

        if cb_data == "prov_noop":
            await self._answer(cb_id, "")
            return

        if cb_data == "prov_back":
            await self._answer(cb_id, "")
            await self.channel._handle_providers(chat_id, user_id, message_id=message_id)
            return

        # ── Pagination: prov_page_{prov_id}_{tier_code}_{page} ──────────────
        if cb_data.startswith("prov_page_"):
            rest = cb_data[len("prov_page_") :]
            # format: {prov_id}_{tier_code}_{page}  (prov_id may contain underscores)
            parts = rest.rsplit("_", 2)
            if len(parts) == 3:
                prov_id_p, tier_code, page_str = parts
                try:
                    page_num = int(page_str)
                except ValueError:
                    page_num = 0
                await self._answer(cb_id, "")
                await self.channel._show_provider_model_picker(
                    chat_id,
                    prov_id_p,
                    page=page_num,
                    selected_tier=tier_code,
                    message_id=message_id,
                    show_models=True,
                )
            else:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_cb"))
            return

        # ── Activate provider: prov_activate_{prov_id} ──────────────────────
        if cb_data.startswith("prov_activate_"):
            prov_id_a = cb_data[len("prov_activate_") :]
            try:
                from navig.providers.registry import get_provider

                manifest = get_provider(prov_id_a)
                await self._activate_provider_with_defaults(
                    cb_id, chat_id, message_id, prov_id_a, manifest
                )
            except Exception as exc:
                logger.warning("Provider activation failed (prov_activate_): %s", exc)
                await self._answer(cb_id, _i18n.t("tg.kbd.activation_failed"), show_alert=True)
            return

        # ── Deactivate provider: prov_deactivate_{prov_id} ──────────────────
        if cb_data.startswith("prov_deactivate_"):
            prov_id_d = cb_data[len("prov_deactivate_") :]
            try:
                from navig.providers.registry import get_provider as _gp

                _manifest_d = _gp(prov_id_d)
                _dname = (
                    (getattr(_manifest_d, "display_name", None) or prov_id_d)
                    if _manifest_d
                    else prov_id_d
                )
                _demoji = getattr(_manifest_d, "emoji", "") if _manifest_d else ""
            except Exception:
                _dname = prov_id_d
                _demoji = ""
            if hasattr(self.channel, "_deactivate_provider"):
                try:
                    self.channel._deactivate_provider(prov_id_d)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Provider deactivation failed for %s: %s", prov_id_d, exc)
            # Arm session-level raw mode so the very next message doesn't hit a stale provider
            if hasattr(self.channel, "_set_one_shot_noai"):
                self.channel._set_one_shot_noai(user_id)
            else:
                self.channel._user_model_prefs[user_id] = "noai"
            await self._answer(
                cb_id,
                _i18n.t("tg.kbd.prov_deactivated", name=f"{_demoji} {_dname}".strip()),
            )
            # Refresh the picker in-place so the Activate button appears again
            try:
                await self.channel._show_provider_model_picker(
                    chat_id,
                    prov_id_d,
                    page=0,
                    selected_tier="s",
                    message_id=message_id,
                    show_models=False,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Picker refresh after deactivation failed for %s: %s", prov_id_d, exc
                )
            return

        # Providers that open a full model↔tier picker
        # Static map for known providers + dynamic fallback via registry
        picker_map: dict = {
            "prov_openrouter": "openrouter",
            "prov_github": "github_models",
            "prov_github_models": "github_models",
            "prov_nvidia": "nvidia",
            "prov_nvidia_nim": "nvidia",
            "prov_ollama": "ollama",
            "prov_xai": "xai",
            "prov_openai": "openai",
            "prov_anthropic": "anthropic",
            "prov_google": "google",
            "prov_groq": "groq",
            "prov_mistral": "mistral",
            "prov_llamacpp": "llamacpp",
            "prov_airllm": "airllm",
        }
        if cb_data in picker_map:
            prov_id = picker_map[cb_data]
            # Answer the callback immediately so Telegram removes the loading
            # spinner regardless of how long the picker takes to render.
            await self._answer(cb_id, "")
            # Push "providers" onto the nav stack so Back returns to providers list.
            _nav = self.channel._get_navigation_state(chat_id)
            _stk = _nav.setdefault("screen_stack", ["main"])
            if not _stk or _stk[-1] != "providers":
                _stk.append("providers")
            try:
                await self.channel._show_provider_model_picker(
                    chat_id,
                    prov_id,
                    page=0,
                    selected_tier="s",
                    message_id=message_id,
                )
            except TypeError as exc:
                err = str(exc)
                signature_mismatch = (
                    "unexpected keyword argument" in err
                    or "positional argument" in err
                    or "required positional argument" in err
                )
                if signature_mismatch:
                    await self.channel._show_provider_model_picker(chat_id, prov_id=prov_id)
                else:
                    logger.warning(
                        "Provider picker failed for %s: %s",
                        prov_id,
                        exc,
                    )
                    try:
                        await self.channel._show_provider_model_picker(chat_id, prov_id)
                    except Exception:
                        # Callback already answered; fall back to providers hub silently.
                        try:
                            await self.channel._handle_providers(
                                chat_id, user_id, message_id=message_id
                            )
                        except TypeError:
                            await self.channel._handle_providers(chat_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Provider picker failed for %s: %s",
                    prov_id,
                    exc,
                )
                try:
                    await self.channel._show_provider_model_picker(chat_id, prov_id)
                except Exception:
                    # Callback already answered; fall back to providers hub silently.
                    try:
                        await self.channel._handle_providers(
                            chat_id, user_id, message_id=message_id
                        )
                    except TypeError:
                        await self.channel._handle_providers(chat_id)
            return

        # Deepgram: STT only, no LLM routing
        if cb_data == "prov_deepgram":
            await self._answer(
                cb_id,
                _i18n.t("tg.kbd.deepgram_stt"),
                show_alert=True,
            )
            return

        # ── Customize provider: prov_customize_{prov_id} → open /models ─────
        if cb_data.startswith("prov_customize_"):
            cust_prov_id = cb_data[len("prov_customize_") :]
            await self._answer(cb_id, "")
            try:
                await self.channel._show_models_tier_summary(
                    chat_id,
                    cust_prov_id,
                    message_id=message_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Customize models failed for %s: %s", cust_prov_id, exc)
                await self.channel._handle_providers(chat_id, user_id, message_id=message_id)
            return

        # ── Config: prov_cfg_{prov_id} → prompt user to enter API key ─────────
        if cb_data.startswith("prov_cfg_"):
            cfg_prov_id = cb_data[len("prov_cfg_") :]
            await self._answer(cb_id, "")
            try:
                result = await self.channel._api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": _i18n.t("tg.kb.enter_api_key", name=cfg_prov_id),
                        "parse_mode": "HTML",
                        "reply_markup": {"force_reply": True, "selective": True},
                    },
                )
                prompt_msg_id = (result or {}).get("result", {}).get("message_id")
            except Exception as exc:
                logger.warning("Failed to send API key prompt for %s: %s", cfg_prov_id, exc)
                prompt_msg_id = None
            if not hasattr(self.channel, "_pending_api_key_input"):
                self.channel._pending_api_key_input = {}
            self.channel._pending_api_key_input[user_id] = {
                "provider": cfg_prov_id,
                "chat_id": chat_id,
                "prompt_msg_id": prompt_msg_id,
            }
            return

        # ── Dynamic provider: prov_{id} → immediate activation ──────────────
        _PROV_ALIASES: dict[str, str] = {
            "github": "github_models",
            "nvidia_nim": "nvidia",
        }
        prov_id = cb_data[len("prov_") :]
        prov_id = _PROV_ALIASES.get(prov_id, prov_id)

        try:
            from navig.providers.registry import get_provider

            manifest = get_provider(prov_id)
        except Exception:  # noqa: BLE001
            manifest = None

        if not manifest:
            await self._answer(cb_id, _i18n.t("tg.kbd.prov_info_unavail", prov_id=prov_id))
            return

        # Activate with curated defaults via shared helper
        try:
            await self._activate_provider_with_defaults(
                cb_id, chat_id, message_id, prov_id, manifest
            )
        except Exception as exc:
            logger.warning("Provider activation failed (prov_*): %s", exc)
            await self._answer(cb_id, _i18n.t("tg.kbd.activation_failed"), show_alert=True)

    async def _handle_provider_model_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle tier-first provider picker callbacks.

        Supported callback formats:
        - `pmv_{prov_id}_{tier_code}_{page}`: switch viewed tier
        - `pms_{prov_id}_{model_idx}_{tier_code}_{page}`: assign selected model to tier
        """
        if cb_data.startswith("pmv_"):
            rest = cb_data[4:]
            parts = rest.rsplit("_", 2)
            if len(parts) != 3:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_tier_switch"))
                return
            prov_id, tier_code, page_str = parts
            if tier_code not in _TIER_CODE_MAP:
                await self._answer(cb_id, _i18n.t("tg.kbd.unknown_tier_code"))
                return
            try:
                page = int(page_str)
            except ValueError:
                page = 0
            await self._answer(cb_id, "")
            try:
                await self.channel._show_provider_model_picker(
                    chat_id,
                    prov_id,
                    page=page,
                    selected_tier=tier_code,
                    message_id=message_id,
                    show_models=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Provider tier tab render failed for %s/%s: %s",
                    prov_id,
                    tier_code,
                    exc,
                )
            return

        if not cb_data.startswith("pms_"):
            await self._answer(cb_id, _i18n.t("tg.kbd.unknown_model_action"))
            return

        rest = cb_data[4:]
        parts = rest.rsplit("_", 3)
        if len(parts) != 4:
            await self._answer(cb_id, _i18n.t("tg.kbd.bad_assign"))
            return
        prov_id, model_idx_str, tier_code, page_str = parts

        if tier_code not in _TIER_CODE_MAP:
            await self._answer(cb_id, _i18n.t("tg.kbd.unknown_tier_code"))
            return
        tier, tier_label = _TIER_CODE_MAP[tier_code]
        tier_label = _i18n.t(tier_label)

        try:
            model_idx = int(model_idx_str)
        except ValueError:
            await self._answer(cb_id, _i18n.t("tg.kbd.bad_model_index"))
            return
        try:
            page = int(page_str)
        except ValueError:
            page = 0

        models: list = []
        try:
            from navig.providers.registry import get_provider

            manifest = get_provider(prov_id)
        except Exception:
            manifest = None

        if hasattr(self.channel, "_resolve_provider_models"):
            try:
                models = await self.channel._resolve_provider_models(prov_id, manifest=manifest)
            except Exception:
                logger.warning("Provider model resolution failed for pms_%s", prov_id)
                await self._answer(cb_id, _i18n.t("tg.kbd.models_load_failed"), show_alert=True)
                return

        if model_idx < 0 or model_idx >= len(models):
            await self._answer(cb_id, _i18n.t("tg.kbd.model_oor"))
            return
        model = models[model_idx]

        # --- Update hybrid router (optional) ---
        try:
            from navig.agent.ai_client import get_ai_client

            router = get_ai_client().model_router
            if router and router.is_active:
                slot = router.cfg.slot_for_tier(tier)
                slot.provider = prov_id
                slot.model = model
                if hasattr(self.channel, "_persist_hybrid_router_assignments"):
                    self.channel._persist_hybrid_router_assignments(router.cfg)
        except Exception:
            logger.debug("Hybrid router update skipped for pms_ assignment")

        # --- Always update primary LLM Mode Router ---
        mode_router_saved = True
        try:
            if hasattr(self.channel, "_update_llm_mode_router"):
                self.channel._update_llm_mode_router(prov_id, {tier: model})
        except Exception:  # noqa: BLE001
            mode_router_saved = False
            logger.warning("LLM mode router update failed for pms_ assignment; model not saved")
        if mode_router_saved:
            await self._answer(
                cb_id, _i18n.t("tg.kbd.model_saved", tier=tier_label, model=model[:40])
            )
        else:
            await self._answer(cb_id, _i18n.t("tg.kbd.model_not_saved"), show_alert=True)
        try:
            from navig.commands.init import mark_chat_onboarding_step_completed

            mark_chat_onboarding_step_completed("ai-provider")
        except (ImportError, AttributeError, TypeError, ValueError):
            logger.debug("Unable to mark ai-provider step after tier assignment")
        try:
            await self.channel._show_provider_model_picker(
                chat_id,
                prov_id,
                page=page,
                selected_tier=tier_code,
                message_id=message_id,
                show_models=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Provider picker refresh skipped after successful pms_: %s", exc)

    # ── Provider control surface callback handlers ───────────────────────

    async def _handle_hybrid_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle hybrid routing callbacks (hyb_* prefix).

        Callback formats:
        - hyb_tier_{tier}          : show provider picker for a specific tier
        - hyb_pick_{prov_id}       : quick-pick provider (applies to last selected tier)
        - hyb_assign_{tier}_{prov} : assign provider to tier as session override
        - hyb_save                 : save session overrides to durable config
        - hyb_reset                : clear session tier overrides
        - hyb_enable               : enable hybrid routing in-process + config
        """
        if cb_data == "hyb_enable":
            await self._answer(cb_id, "")
            try:
                from navig.config import get_config_manager

                cfg_mgr = get_config_manager()
                cfg_mgr.update_global_config({"routing": {"enabled": True}})
                # Best-effort in-process activation without requiring a daemon restart
                if hasattr(self.channel, "_refresh_ai_runtime_after_router_update"):
                    self.channel._refresh_ai_runtime_after_router_update()
            except Exception as exc:  # noqa: BLE001
                logger.warning("hyb_enable failed: %s", exc)
                await self.channel.send_message(
                    chat_id, _i18n.t("tg.kb.hybrid_enable_failed"), parse_mode=None
                )
                return
            # Re-render hybrid screen so it reflects the new active state
            await self.channel._handle_provider_hybrid(chat_id, user_id, message_id=message_id)
            return

        if cb_data == "hyb_save":
            # Save current session tier overrides to config
            await self._answer(cb_id, "")
            try:
                from navig.gateway.channels.telegram_sessions import get_session_manager

                sm = get_session_manager()
                overrides = sm.get_all_session_overrides(chat_id, user_id)

                saved_any = False
                tier_models: dict[str, str] = {}
                tier_providers: dict[str, str] = {}
                for tier in ("small", "big", "coder_big"):
                    prov = overrides.get(f"tier_{tier}_provider", "")
                    model = overrides.get(f"tier_{tier}_model", "")
                    if prov and model:
                        tier_models[tier] = model
                        tier_providers[tier] = prov
                        saved_any = True

                if saved_any and tier_providers:
                    if hasattr(self.channel, "_update_llm_mode_router"):
                        # Group tiers by provider so each provider's modes are updated together.
                        by_provider: dict[str, dict[str, str]] = {}
                        for tier, prov in tier_providers.items():
                            by_provider.setdefault(prov, {})[tier] = tier_models[tier]
                        for prov, tiers in by_provider.items():
                            self.channel._update_llm_mode_router(prov, tiers)
                    # Also update hybrid router slots with per-tier providers.
                    try:
                        from navig.agent.ai_client import get_ai_client

                        router = get_ai_client().model_router
                        if router and router.is_active:
                            for tier, model in tier_models.items():
                                slot = router.cfg.slot_for_tier(tier)
                                slot.provider = tier_providers[tier]
                                slot.model = model
                            if hasattr(self.channel, "_persist_hybrid_router_assignments"):
                                self.channel._persist_hybrid_router_assignments(router.cfg)
                    except Exception:  # noqa: BLE001
                        pass

                    # Clear the session overrides after saving
                    sm.clear_session_overrides(chat_id, user_id)

                    await self.channel.send_message(
                        chat_id,
                        _i18n.t("tg.kb.overrides_saved"),
                        parse_mode=None,
                    )
                else:
                    await self.channel.send_message(
                        chat_id,
                        _i18n.t("tg.kb.overrides_none"),
                        parse_mode=None,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("hyb_save failed: %s", exc)
                await self.channel.send_message(
                    chat_id, _i18n.t("tg.kb.overrides_save_failed"), parse_mode=None
                )
            return

        if cb_data == "hyb_reset":
            await self._answer(cb_id, "")
            await self.channel._handle_provider_reset(chat_id, user_id, message_id=message_id)
            return

        # hyb_tier_{tier} — show providers for this tier
        if cb_data.startswith("hyb_tier_"):
            tier = cb_data[len("hyb_tier_") :]
            if tier not in ("small", "big", "coder_big"):
                await self._answer(cb_id, _i18n.t("tg.kbd.unknown_tier"))
                return
            await self._answer(cb_id, "")
            # Show a provider list scoped to this tier
            await self._show_hybrid_tier_picker(chat_id, message_id, user_id, tier)
            return

        # hyb_pick_{prov_id} — quick-pick provider (needs tier context)
        if cb_data.startswith("hyb_pick_"):
            prov_id = cb_data[len("hyb_pick_") :]
            await self._answer(cb_id, "")
            # Show tier assignment buttons for this provider
            await self._show_hybrid_provider_tiers(chat_id, message_id, user_id, prov_id)
            return

        # hyb_assign_{tier}_{prov_id} — assign provider to specific tier (session)
        if cb_data.startswith("hyb_assign_"):
            rest = cb_data[len("hyb_assign_") :]
            # tier_provid: tier is small/big/coder_big, rest is provider id
            for tier in ("coder_big", "big", "small"):  # longest first
                if rest.startswith(f"{tier}_"):
                    prov_id = rest[len(f"{tier}_") :]
                    break
            else:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_assign"))
                return

            # Resolve best model for this provider+tier
            try:
                from navig.providers.registry import get_provider

                manifest = get_provider(prov_id)
                models = await self.channel._resolve_provider_models(prov_id, manifest=manifest)
                defaults = self.channel._select_curated_tier_defaults(prov_id, models)
                model = defaults.get(tier, models[0] if models else "")
            except Exception:  # noqa: BLE001
                model = ""

            if not model:
                await self._answer(cb_id, _i18n.t("tg.kbd.no_model"), show_alert=True)
                return

            # Set as session override
            try:
                from navig.gateway.channels.telegram_sessions import get_session_manager

                sm = get_session_manager()
                sm.set_session_override(chat_id, user_id, f"tier_{tier}_provider", prov_id)
                sm.set_session_override(chat_id, user_id, f"tier_{tier}_model", model)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to set session override for hyb_assign: %s", exc)

            short = model.split("/")[-1].split(":")[-1]
            tier_emoji = {"small": "⚡", "big": "🧠", "coder_big": "💻"}
            await self._answer(
                cb_id,
                _i18n.t(
                    "tg.kbd.tier_session", emoji=tier_emoji.get(tier, "📝"), tier=tier, model=short
                ),
            )

            # Refresh hybrid view
            await self.channel._handle_provider_hybrid(chat_id, user_id, message_id=message_id)
            return

        await self._answer(cb_id, _i18n.t("tg.kbd.unknown_hybrid"))

    async def _show_hybrid_tier_picker(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        tier: str,
    ) -> None:
        """Show connected providers to assign to a specific tier."""
        try:
            from navig.providers.discovery import list_connected_providers
        except Exception:  # noqa: BLE001
            return

        providers = list_connected_providers()
        connected = [p for p in providers if p.connected]

        tier_emoji = {"small": "⚡", "big": "🧠", "coder_big": "💻"}
        tier_label = {
            "small": _i18n.t("tg.kbd.tier_n_small"),
            "big": _i18n.t("tg.kbd.tier_n_big"),
            "coder_big": _i18n.t("tg.kbd.tier_n_code"),
        }

        lines = [
            _i18n.t(
                "tg.kbd.pick_provider",
                emoji=tier_emoji.get(tier, "📝"),
                tier=tier_label.get(tier, tier),
            ),
            "",
            _i18n.t("tg.kbd.session_override_note"),
        ]

        keyboard: list[list[dict[str, str]]] = []
        for p in connected:
            keyboard.append(
                [
                    {
                        "text": f"{p.emoji} {p.display_name}",
                        "callback_data": f"hyb_assign_{tier}_{p.id}",
                    }
                ]
            )
        keyboard.append(
            [
                {"text": _i18n.t("tg.kb.back"), "callback_data": "pu_hybrid"},
                {"text": _i18n.t("tg.kb.close_alt"), "callback_data": "prov_close"},
            ]
        )

        text_payload = "\n".join(lines)
        try:
            await self.channel.edit_message(
                chat_id, message_id, text_payload, parse_mode="HTML", keyboard=keyboard
            )
        except Exception:  # noqa: BLE001
            await self.channel.send_message(
                chat_id, text_payload, parse_mode="HTML", keyboard=keyboard
            )

    async def _show_hybrid_provider_tiers(
        self,
        chat_id: int,
        message_id: int,
        user_id: int,
        prov_id: str,
    ) -> None:
        """Show tier assignment buttons for a specific provider."""
        emoji, name = "🤖", prov_id
        try:
            from navig.providers.registry import get_provider

            manifest = get_provider(prov_id)
            if manifest:
                emoji = manifest.emoji
                name = manifest.display_name
        except Exception:  # noqa: BLE001
            pass

        lines = [
            _i18n.t("tg.kbd.assign_tier", emoji=emoji, name=html.escape(name)),
            "",
            _i18n.t("tg.kbd.assign_tier_hint"),
        ]

        keyboard: list[list[dict[str, str]]] = [
            [
                {
                    "text": _i18n.t("tg.kb.tier_small"),
                    "callback_data": f"hyb_assign_small_{prov_id}",
                },
                {"text": _i18n.t("tg.kb.tier_big"), "callback_data": f"hyb_assign_big_{prov_id}"},
                {
                    "text": _i18n.t("tg.kb.tier_code"),
                    "callback_data": f"hyb_assign_coder_big_{prov_id}",
                },
            ],
            [
                {"text": _i18n.t("tg.kb.back"), "callback_data": "pu_hybrid"},
                {"text": _i18n.t("tg.kb.close_alt"), "callback_data": "prov_close"},
            ],
        ]

        text_payload = "\n".join(lines)
        try:
            await self.channel.edit_message(
                chat_id, message_id, text_payload, parse_mode="HTML", keyboard=keyboard
            )
        except Exception:  # noqa: BLE001
            await self.channel.send_message(
                chat_id, text_payload, parse_mode="HTML", keyboard=keyboard
            )

    async def _handle_vision_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle vision picker callbacks (vis_* prefix).

        Callback formats:
        - vis_{prov_id}:{model_name} : set vision model as session override
        - vis_clear                   : clear vision session override
        """
        if cb_data == "vis_clear":
            try:
                from navig.gateway.channels.telegram_sessions import get_session_manager

                sm = get_session_manager()
                sm.set_session_override(chat_id, user_id, "vision_provider", "")
                sm.set_session_override(chat_id, user_id, "vision_model", "")
            except Exception:  # noqa: BLE001
                pass
            await self._answer(cb_id, _i18n.t("tg.kbd.vision_cleared"))
            # Refresh vision picker
            await self.channel._handle_provider_vision(chat_id, user_id, message_id=message_id)
            return

        # vis_{prov_id}:{model_name}
        rest = cb_data[4:]  # strip "vis_"
        if ":" not in rest:
            await self._answer(cb_id, _i18n.t("tg.kbd.invalid_vision"))
            return

        prov_id, model_name = rest.split(":", 1)

        # Model name may be truncated by callback_data 64-byte limit.
        # If truncated, try to find the full model name from the provider.
        if model_name:
            try:
                from navig.providers.registry import get_provider

                manifest = get_provider(prov_id)
                if manifest:
                    for m in manifest.models:
                        if m == model_name or m.startswith(model_name):
                            model_name = m
                            break
            except Exception:  # noqa: BLE001
                pass

        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            sm.set_session_override(chat_id, user_id, "vision_provider", prov_id)
            sm.set_session_override(chat_id, user_id, "vision_model", model_name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to set vision session override: %s", exc)
            await self._answer(cb_id, _i18n.t("tg.kbd.override_not_saved"), show_alert=True)
            return

        short = model_name.split("/")[-1].split(":")[-1]
        await self._answer(cb_id, _i18n.t("tg.kbd.vision_set", model=short))
        # Refresh vision picker
        await self.channel._handle_provider_vision(chat_id, user_id, message_id=message_id)

    async def _handle_provider_utility_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle utility button callbacks from provider hub (pu_* prefix).

        Callback formats:
        - pu_hybrid         : open hybrid routing view
        - pu_vision         : open vision picker
        - pu_show           : open routing state view
        - pu_reset_session  : reset all session overrides
        """
        if cb_data == "pu_hybrid":
            await self._answer(cb_id, "")
            await self.channel._handle_provider_hybrid(chat_id, user_id, message_id=message_id)
            return

        if cb_data == "pu_vision":
            await self._answer(cb_id, "")
            await self.channel._handle_provider_vision(chat_id, user_id, message_id=message_id)
            return

        if cb_data == "pu_show":
            await self._answer(cb_id, "")
            await self.channel._handle_provider_show(chat_id, user_id, message_id=message_id)
            return

        if cb_data == "pu_reset_session":
            await self._answer(cb_id, "")
            await self.channel._handle_provider_reset(chat_id, user_id, message_id=message_id)
            return

        if cb_data == "pu_voice":
            await self._answer(cb_id, "")
            await self.channel._handle_voice_menu(chat_id, user_id, message_id=message_id)
            return

        await self._answer(cb_id, _i18n.t("engine.toast.unknown"), show_alert=True)

    # ── End provider control surface callbacks ───────────────────────────

    async def _handle_models_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle /models interactive flow callbacks (mdl_* namespace).

        Callback formats:
        - mdl_close                         : delete message
        - mdl_chgprov                       : navigate to /providers
        - mdl_prov_{prov_id}                : activate provider + show tier summary
        - mdl_tier_{prov_id}_{tier_code}    : show model list for tier
        - mdl_sel_{prov_id}_{idx}_{tc}_{pg} : assign model to tier
        - mdl_page_{prov_id}_{tc}_{page}    : paginate model list
        - mdl_back_tiers_{prov_id}          : back to tier summary
        """
        if cb_data == "mdl_close":
            await self._answer(cb_id, _i18n.t("tg.kbd.closed_x"))
            try:
                await self.channel._api_call(
                    "deleteMessage",
                    {"chat_id": chat_id, "message_id": message_id},
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Exception suppressed: %s", exc)
            return

        if cb_data == "mdl_chgprov":
            await self._answer(cb_id, "")
            await self.channel._handle_providers(chat_id, user_id, message_id=message_id)
            return

        # ── Activate provider from models picker: mdl_prov_{prov_id} ────────
        if cb_data.startswith("mdl_prov_"):
            prov_id = cb_data[len("mdl_prov_") :]
            try:
                from navig.providers.registry import get_provider

                manifest = get_provider(prov_id)
            except Exception:  # noqa: BLE001
                manifest = None

            if not manifest:
                await self._answer(cb_id, _i18n.t("tg.kbd.unknown_provider", prov_id=prov_id))
                return

            try:
                await self._activate_provider_with_defaults(
                    cb_id, chat_id, message_id, prov_id, manifest
                )
            except Exception as exc:
                logger.warning("Provider activation failed (mdl_prov_): %s", exc)
                await self._answer(cb_id, _i18n.t("tg.kbd.activation_failed"), show_alert=True)
            return

        # ── Show model list for tier: mdl_tier_{prov_id}_{tier_code} ────────
        if cb_data.startswith("mdl_tier_"):
            rest = cb_data[len("mdl_tier_") :]
            # tier_code is always a single char at the end
            if len(rest) < 2 or rest[-2] != "_":
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_tier_cb"))
                return
            prov_id = rest[:-2]
            tier_code = rest[-1]
            if not prov_id:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_tier_cb"))
                return
            if tier_code not in _TIER_CODE_MAP:
                await self._answer(cb_id, _i18n.t("tg.kbd.unknown_tier"))
                return
            await self._answer(cb_id, "")
            await self.channel._show_models_model_list(
                chat_id,
                prov_id,
                tier_code,
                page=0,
                message_id=message_id,
            )
            return

        # ── Select model: mdl_sel_{prov_id}_{idx}_{tier_code}_{page} ────────
        if cb_data.startswith("mdl_sel_"):
            rest = cb_data[len("mdl_sel_") :]
            parts = rest.rsplit("_", 3)
            if len(parts) != 4:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_selection"))
                return
            prov_id, idx_str, tier_code, page_str = parts

            if not prov_id:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_selection"))
                return
            if tier_code not in _TIER_CODE_MAP:
                await self._answer(cb_id, _i18n.t("tg.kbd.unknown_tier"))
                return
            tier, tier_label = _TIER_CODE_MAP[tier_code]
            tier_label = _i18n.t(tier_label)

            try:
                model_idx = int(idx_str)
            except ValueError:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_model_index"))
                return
            try:
                page = int(page_str)
            except ValueError:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_index"))
                return
            if page < 0:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_index"))
                return

            # Resolve models
            models_list: list = []
            try:
                from navig.providers.registry import get_provider

                manifest = get_provider(prov_id)
            except Exception:
                manifest = None
            if hasattr(self.channel, "_resolve_provider_models"):
                try:
                    models_list = await self.channel._resolve_provider_models(
                        prov_id, manifest=manifest
                    )
                except Exception:
                    logger.warning("Provider model resolution failed for mdl_sel_%s", prov_id)
                    await self._answer(cb_id, _i18n.t("tg.kbd.models_load_failed"), show_alert=True)
                    return

            if model_idx < 0 or model_idx >= len(models_list):
                await self._answer(cb_id, _i18n.t("tg.kbd.model_oor"))
                return
            model = models_list[model_idx]

            # Update hybrid router (optional)
            try:
                from navig.agent.ai_client import get_ai_client

                router = get_ai_client().model_router
                if router and router.is_active:
                    slot = router.cfg.slot_for_tier(tier)
                    slot.provider = prov_id
                    slot.model = model
                    if hasattr(self.channel, "_persist_hybrid_router_assignments"):
                        self.channel._persist_hybrid_router_assignments(router.cfg)
            except Exception:
                logger.debug("Hybrid router update skipped for mdl_sel_")

            # Always update LLM Mode Router
            mode_router_saved = True
            try:
                if hasattr(self.channel, "_update_llm_mode_router"):
                    self.channel._update_llm_mode_router(prov_id, {tier: model})
            except Exception:  # noqa: BLE001
                mode_router_saved = False
                logger.warning("LLM mode router update failed for mdl_sel_; model not saved")

            short_model = model.split("/")[-1].split(":")[-1]
            if mode_router_saved:
                await self._answer(
                    cb_id, _i18n.t("tg.kbd.model_saved", tier=tier_label, model=short_model[:40])
                )
            else:
                await self._answer(cb_id, _i18n.t("tg.kbd.model_not_saved"), show_alert=True)

            try:
                from navig.commands.init import mark_chat_onboarding_step_completed

                mark_chat_onboarding_step_completed("ai-provider")
            except (ImportError, AttributeError, TypeError, ValueError) as exc:
                logger.debug("Exception suppressed in chat onboarding step: %s", exc)

            # Refresh model list showing new ✅
            try:
                await self.channel._show_models_model_list(
                    chat_id,
                    prov_id,
                    tier_code,
                    page=page,
                    message_id=message_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("Model list refresh skipped after successful mdl_sel_: %s", exc)
            return

        # ── Paginate: mdl_page_{prov_id}_{tier_code}_{page} ────────────────
        if cb_data.startswith("mdl_page_"):
            rest = cb_data[len("mdl_page_") :]
            parts = rest.rsplit("_", 2)
            if len(parts) != 3:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_cb"))
                return
            prov_id, tier_code, page_str = parts
            if not prov_id:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_cb"))
                return
            if tier_code not in _TIER_CODE_MAP:
                await self._answer(cb_id, _i18n.t("tg.kbd.unknown_tier"))
                return
            try:
                page = int(page_str)
            except ValueError:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_index"))
                return
            if page < 0:
                await self._answer(cb_id, _i18n.t("tg.kbd.bad_page_index"))
                return
            await self._answer(cb_id, "")
            await self.channel._show_models_model_list(
                chat_id,
                prov_id,
                tier_code,
                page=page,
                message_id=message_id,
            )
            return

        # ── Back to tier summary: mdl_back_tiers_{prov_id} ─────────────────
        if cb_data.startswith("mdl_back_tiers_"):
            prov_id = cb_data[len("mdl_back_tiers_") :]
            await self._answer(cb_id, "")
            await self.channel._show_models_tier_summary(
                chat_id,
                prov_id,
                message_id=message_id,
            )
            return

        # Fallback
        await self._answer(cb_id, _i18n.t("tg.kbd.unknown_models_action"))

    async def _handle_debug_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle debug button presses (dbg_* callbacks).
        dbg_trace → show /trace snapshot for the pressing user.
        """
        await self._answer(cb_id, _i18n.t("tg.kb.fetching_trace"))
        if cb_data == "dbg_trace":
            try:
                await self.channel._handle_trace(chat_id, user_id)
            except Exception as exc:
                logger.debug("Debug trace callback failed: %s", exc)
                await self.channel.send_message(
                    chat_id, _i18n.t("tg.kb.trace_unavailable"), parse_mode=None
                )
        else:
            await self.channel.send_message(
                chat_id, _i18n.t("tg.kb.unknown_debug_action", action=cb_data), parse_mode=None
            )

    async def _handle_trace_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle /trace action buttons: refresh, providers, model, close."""
        if cb_data == "trace_refresh":
            await self._answer(cb_id, _i18n.t("tg.kbd.refreshing"))
            # Refresh redraws the message it was pressed on. It used to delete and
            # re-send, which left a trail of dead traces in a busy chat.
            try:
                await self.channel._handle_trace(chat_id, user_id, message_id=message_id)
            except Exception as exc:
                logger.debug("Trace refresh failed: %s", exc)
        elif cb_data == "trace_providers":
            await self._answer(cb_id, "")
            await self.channel._handle_providers(chat_id, user_id, message_id=message_id)
        elif cb_data == "trace_model":
            await self._answer(cb_id, "")
            await self.channel._handle_models_command(chat_id, user_id, message_id=message_id)
        elif cb_data == "trace_close":
            try:
                await self.channel._api_call(
                    "deleteMessage",
                    {"chat_id": chat_id, "message_id": message_id},
                )
                await self._answer(cb_id, "")
            except Exception:
                await self._answer(cb_id, "")
        else:
            await self._answer(cb_id, "")

    async def _run_audio_conversion(
        self,
        key: tuple,
        chat_id: int,
        file_id: str,
        action: str,
        meta: dict,
        message_id: int,
    ) -> None:
        """The ⏩/🐢 conversion, run off the update consumer; releases *key* when done."""
        completed = False
        try:
            ok, detail = await self.channel._edit_audio_and_reply(
                chat_id, file_id, action, meta=meta, reply_to_message_id=message_id
            )
            completed = True
        except Exception as exc:  # noqa: BLE001 - detached: nobody else would report it
            logger.warning("audio %s conversion failed for chat=%s: %s", action, chat_id, exc)
            ok, detail = False, "Couldn't convert that file — try again."
        finally:
            self._release_job(key, completed=completed)
        if not ok:
            await self.channel.send_message(chat_id, f"⚠️ {detail}", parse_mode=None)

    async def _handle_audio_file_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle action buttons for received audio/music files (audmsg:{action}:{file_id})."""
        import asyncio as _asyncio

        parts = cb_data.split(":", 2)  # ["audmsg", action, short_id]
        action = parts[1] if len(parts) > 1 else ""
        short_id = parts[2] if len(parts) > 2 else ""

        try:
            from navig.gateway.channels.telegram_voice import _af_cache

            meta = _af_cache.get(short_id, {})
        except Exception:
            meta = {}

        # The card outlives the cache: `_af_cache` keeps the 500 most recent entries, so
        # a button pressed on an older message finds nothing. The previous fallback used
        # the short_id AS the file_id — a 12-hex string Telegram has never heard of — so
        # an expired card failed deep inside getFile with an opaque error. Say what
        # happened instead; the user's fix is to send the file again.
        if not meta and action != "dismiss":
            await self._answer(cb_id, _i18n.t("tg.kbd.card_expired"), show_alert=True)
            return

        file_id = meta.get("file_id", short_id)
        is_speech = meta.get("is_speech", False)

        if action in ("speed", "slowed"):
            # One conversion per (chat, file, mode) at a time. Telegram issues a NEW
            # callback id for every press, so `_answered_callback_ids` cannot deduplicate
            # this: a double-tap would download the file twice, run ffmpeg twice and send
            # two identical tracks back. The key includes the mode so ⏩ and 🐢 on the same
            # file still run concurrently — they are different requests.
            key = (chat_id, short_id, action)
            if not self._claim_job(key):
                await self._answer(cb_id, _i18n.t("tg.kbd.already_working"), show_alert=False)
                return
            # Answer FIRST: Telegram spins the button until the callback is acknowledged,
            # and re-encoding a long track takes far longer than that spinner tolerates.
            try:
                await self._answer(
                    cb_id,
                    _i18n.t("tg.kbd.speeding_up")
                    if action == "speed"
                    else _i18n.t("tg.kbd.slowing_down"),
                )
            except BaseException:
                self._release_job(key, completed=False)
                raise
            # Detached: in polling mode updates are processed serially, so awaiting the
            # download + ffmpeg (up to 300 s) + upload here would stall every chat. The
            # key stays claimed until the background job finishes.
            from navig.core.background import spawn

            spawn(
                self._run_audio_conversion(key, chat_id, file_id, action, meta, message_id),
                name=f"audio-{action}-{short_id}",
            )
            return

        if action == "dismiss":
            try:
                await self.channel._api_call(
                    "deleteMessage", {"chat_id": chat_id, "message_id": message_id}
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Exception suppressed: %s", exc
                )  # best-effort; failure is non-critical
            await self._answer(cb_id, "")
            return

        if action == "transcribe":
            await self._answer(cb_id, _i18n.t("tg.kbd.transcribing"))
            from navig.gateway.channels.task_card import (
                StepState,
                make_task,
                send_task_card,
                update_task_card,
            )

            view = make_task(
                [
                    ("download", _i18n.t("tg.kbd.step_download")),
                    ("stt", _i18n.t("tg.kbd.step_stt")),
                    ("finalize", _i18n.t("tg.kbd.step_finalize")),
                ],
                title=_i18n.t("tg.kbd.transcribing_title"),
            )

            # Use raw message store if context data not easily available
            if not getattr(self.channel, "task_views", None):
                self.channel.task_views = {}

            await send_task_card(self.channel, chat_id, view)
            self.channel.task_views[view.message_id] = view

            try:
                transcript = await self.channel._transcribe_audio_file(
                    chat_id, file_id, is_voice=is_speech, task_view=view
                )
                if transcript:
                    view.set_step("finalize", StepState.DONE)
                    view.done = True
                    view.running = False
                    view.recompute_percent()
                    await update_task_card(self.channel, chat_id, view, force=True)

                    await self.channel.send_message(
                        chat_id,
                        _i18n.t("tg.kbd.transcript", text=html.escape(transcript)),
                        parse_mode="HTML",
                    )
                else:
                    view.set_step("finalize", StepState.FAILED, _i18n.t("tg.kbd.no_speech"))
                    view.done = True
                    view.running = False
                    view.recompute_percent()
                    await update_task_card(self.channel, chat_id, view, force=True)

                    await self.channel.send_message(
                        chat_id,
                        _i18n.t("tg.kb.transcription_failed"),
                    )
            except Exception as exc:
                import logging

                logging.getLogger("navig").warning("audmsg:transcribe error: %s", exc)
                view.set_step("finalize", StepState.FAILED, str(exc)[:50])
                view.done = True
                view.running = False
                view.recompute_percent()
                await update_task_card(self.channel, chat_id, view, force=True)

                await self.channel.send_message(
                    chat_id,
                    _i18n.t("tg.kb.transcription_failed"),
                )
            return

        if action == "identify":
            await self._answer(cb_id, _i18n.t("tg.kbd.looking_up"))
            title = meta.get("title") or _i18n.t("tg.kbd.an_audio_file")
            performer = meta.get("performer") or ""
            duration = int(meta.get("duration") or 0)
            mins, secs = divmod(duration, 60)

            prompt = f'The user sent an audio file titled "{title}"'
            if performer:
                prompt += f" by {performer}"
            if duration:
                prompt += f" ({mins}:{secs:02d} long)"
            prompt += ". Tell the user what you know about this track or artist in 2-3 short sentences. If you don't recognise it, say so honestly."

            try:
                from navig.llm.generate import llm_generate

                reply = await _asyncio.to_thread(
                    llm_generate,
                    messages=[{"role": "user", "content": prompt}],
                    mode="chat",
                )
                await self.channel.send_message(chat_id, reply or _i18n.t("tg.kb.nothing_found"))
            except Exception as exc:
                logger.warning("audmsg:identify error: %s", exc)
                await self.channel.send_message(chat_id, _i18n.t("tg.kb.lookup_failed"))
            return

        if action == "info":
            await self._answer(cb_id, "ℹ️")
            title = meta.get("title") or _i18n.t("tg.kb.unknown")
            performer = meta.get("performer") or "—"
            duration = int(meta.get("duration") or 0)
            file_size = int(meta.get("file_size") or 0)
            mime_type = meta.get("mime_type") or "—"
            mins, secs = divmod(duration, 60)
            dur_str = f"{mins}:{secs:02d}" if duration else "—"
            size_str = f"{file_size // 1024:,} KB" if file_size else "—"
            kind = _i18n.t("tg.kb.kind_voice" if is_speech else "tg.kb.kind_music")
            info_text = _i18n.t(
                "tg.kb.file_info",
                title=html.escape(title),
                artist=html.escape(performer),
                duration=dur_str,
                size=size_str,
                mime=html.escape(mime_type),
                kind=kind,
            )
            await self.channel.send_message(chat_id, info_text, parse_mode="HTML")
            return

        if action == "lang":
            await self._answer(cb_id, _i18n.t("tg.kb.detecting_language"))
            try:
                transcript = await self.channel._transcribe_audio_file(
                    chat_id, file_id, is_voice=True
                )
                if transcript:
                    # Ask LLM what language the transcript is in
                    try:
                        from navig.llm.generate import llm_generate

                        prompt = f'What language is this text written in? Reply with only the language name.\n\n"{transcript[:500]}"'
                        lang_reply = await _asyncio.to_thread(
                            llm_generate,
                            messages=[{"role": "user", "content": prompt}],
                            mode="chat",
                        )
                        await self.channel.send_message(
                            chat_id,
                            _i18n.t(
                                "tg.kb.detected_language",
                                language=html.escape(lang_reply or _i18n.t("tg.kb.unknown")),
                            ),
                            parse_mode="HTML",
                        )
                    except Exception as _lde:  # noqa: BLE001
                        logger.debug("audmsg:lang inner error: %s", _lde)
                        await self.channel.send_message(chat_id, _i18n.t("tg.kb.lang_failed"))
                else:
                    await self.channel.send_message(chat_id, _i18n.t("tg.kb.lang_no_transcript"))
            except Exception as exc:
                logger.warning("audmsg:lang error: %s", exc)
                await self.channel.send_message(chat_id, _i18n.t("tg.kb.lang_failed"))
            return

        await self._answer(cb_id, "")

    async def _handle_evening_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Delegate to ResponseKeyboardBuilder._handle_evening_callback."""
        await ResponseKeyboardBuilder._handle_evening_callback(
            self, cb_id, cb_data, chat_id, message_id, user_id
        )

    # The evening card's screens are methods on ResponseKeyboardBuilder, but callbacks
    # reach them through this class by unbound call — so each one needs a stub here.
    async def _eve_edit_card(self, *args, **kwargs):
        return await ResponseKeyboardBuilder._eve_edit_card(self, *args, **kwargs)

    async def _eve_show_picker(self, *args, **kwargs):
        return await ResponseKeyboardBuilder._eve_show_picker(self, *args, **kwargs)

    async def _eve_pick(self, *args, **kwargs):
        return await ResponseKeyboardBuilder._eve_pick(self, *args, **kwargs)

    async def _eve_ask(self, *args, **kwargs):
        return await ResponseKeyboardBuilder._eve_ask(self, *args, **kwargs)

    async def _eve_render_evening(self, *args, **kwargs):
        return await ResponseKeyboardBuilder._eve_render_evening(self, *args, **kwargs)

    def _eve_picks_write(self, *args, **kwargs):
        return ResponseKeyboardBuilder._eve_picks_write(self, *args, **kwargs)

    def _eve_pick_text(self, *args, **kwargs):
        return ResponseKeyboardBuilder._eve_pick_text(self, *args, **kwargs)

    async def _handle_morning_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Delegate to ResponseKeyboardBuilder._handle_morning_callback."""
        await ResponseKeyboardBuilder._handle_morning_callback(
            self, cb_id, cb_data, chat_id, message_id, user_id
        )

    async def _handle_reminder_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Delegate to ResponseKeyboardBuilder._handle_reminder_callback."""
        await ResponseKeyboardBuilder._handle_reminder_callback(
            self, cb_id, cb_data, chat_id, message_id, user_id
        )

    async def _rem_show(self, *args, **kwargs):
        return await ResponseKeyboardBuilder._rem_show(self, *args, **kwargs)

    async def _handle_heard_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle voice Heard: action cards."""
        if cb_data == "heard_process":
            # The transcript is in the message text; just dismiss and let the pipeline run
            await self._answer(cb_id, _i18n.t("tg.kbd.processing"))
        elif cb_data == "heard_retry":
            await self._answer(cb_id, _i18n.t("tg.kbd.heard_retry"))
        elif cb_data == "heard_edit":
            await self._answer(cb_id, _i18n.t("tg.kbd.heard_edit"))
        else:
            await self._answer(cb_id, "")

    async def _handle_settings_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        message_id: int,
        user_id: int,
    ) -> None:
        """Handle /settings inline button presses (st_* callbacks)."""
        is_group = chat_id < 0

        # Resolve session
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session = sm.get_or_create_session(chat_id, user_id, is_group)
        except Exception as exc:
            logger.warning("Settings session error: %s", exc)
            await self._answer(cb_id, _i18n.t("tg.kbd.session_error"))
            return

        # Close / dismiss
        if cb_data == "st_close":
            await self._answer(cb_id, _i18n.t("tg.kbd.settings_closed"))
            try:
                await self.channel._api_call(
                    "deleteMessage",
                    {
                        "chat_id": chat_id,
                        "message_id": message_id,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Exception suppressed: %s", exc
                )  # best-effort; failure is non-critical
            return

        # Map callback → (field, value) or toggle
        _TOGGLE = {
            "st_voice": "voice_enabled",
            "st_stt": "stt_enabled",
            "st_grp": "voice_in_groups",
            "st_vr": "voice_replies",
        }
        _SELECT = {
            "st_tts_a": ("tts_provider", "auto"),
            "st_tts_g": ("tts_provider", "google_cloud"),
            "st_tts_e": ("tts_provider", "edge"),
            "st_tts_o": ("tts_provider", "openai"),
            "st_tts_d": ("tts_provider", "deepgram"),
            "st_tts_r": ("tts_provider", "openrouter"),
            "st_tts_m": ("tts_provider", "mimo"),
            "st_vrv_text": ("voice_response_to_voice", "text"),
            "st_vrv_voice": ("voice_response_to_voice", "voice"),
            "st_vrv_auto": ("voice_response_to_voice", "auto"),
            "st_vrt_text": ("voice_response_to_text", "text"),
            "st_vrt_voice": ("voice_response_to_text", "voice"),
            "st_vrt_off": ("voice_response_to_text", "off"),
            "st_mode_a": ("ai_mode", ""),
            "st_mode_t": ("ai_mode", "talk"),
            "st_mode_r": ("ai_mode", "reason"),
            "st_mode_c": ("ai_mode", "code"),
        }

        def _onoff(flag: bool) -> str:
            return _i18n.t("tg.kbd.state_on" if flag else "tg.kbd.state_off")

        _TOAST = {
            "st_voice": lambda s: _i18n.t("tg.kbd.t_voice_toggle", state=_onoff(s.voice_enabled)),
            "st_stt": lambda s: _i18n.t("tg.kbd.t_stt_toggle", state=_onoff(s.stt_enabled)),
            "st_grp": lambda s: _i18n.t("tg.kbd.t_grp_toggle", state=_onoff(s.voice_in_groups)),
            "st_vr": lambda s: _i18n.t("tg.kbd.t_vr_toggle", state=_onoff(s.voice_replies)),
            "st_tts_a": lambda _: _i18n.t("tg.kbd.tts_auto"),
            "st_tts_g": lambda _: _i18n.t("tg.kbd.tts_google"),
            "st_tts_e": lambda _: _i18n.t("tg.kbd.tts_edge"),
            "st_tts_o": lambda _: _i18n.t("tg.kbd.tts_openai"),
            "st_tts_d": lambda _: _i18n.t("tg.kbd.tts_deepgram"),
            "st_tts_r": lambda _: _i18n.t("tg.kbd.tts_fish"),
            "st_tts_m": lambda _: _i18n.t("tg.kbd.tts_mimo"),
            "st_vrv_text": lambda _: _i18n.t("tg.kbd.vrv_text"),
            "st_vrv_voice": lambda _: _i18n.t("tg.kbd.vrv_voice"),
            "st_vrv_auto": lambda s: _i18n.t(
                "tg.kbd.vrv_auto",
                fallback=_i18n.t("tg.kbd.fb_voice" if s.voice_replies else "tg.kbd.fb_text"),
            ),
            "st_vrt_text": lambda _: _i18n.t("tg.kbd.vrt_text"),
            "st_vrt_voice": lambda _: _i18n.t("tg.kbd.vrt_voice"),
            "st_vrt_off": lambda _: _i18n.t("tg.kbd.vrt_off"),
            "st_mode_a": lambda _: _i18n.t("tg.kbd.mode_a"),
            "st_mode_t": lambda _: _i18n.t("tg.kbd.mode_t"),
            "st_mode_r": lambda _: _i18n.t("tg.kbd.mode_r"),
            "st_mode_c": lambda _: _i18n.t("tg.kbd.mode_c"),
        }

        # ── Navigation callbacks ───────────────────────────────────────────
        _NAV = {
            "st_goto_audio": "_handle_audio_menu",
            "st_goto_voice": "_handle_voice_menu",
            "st_goto_voice_provider": "_handle_provider_voice",
            "st_goto_providers": "_handle_providers_and_models",
            # _handle_mode_menu does not exist — the correct method is _handle_mode
            "st_goto_focus": "_handle_mode",
            "st_goto_model": "_handle_models_command",
            "st_goto_trace": "_handle_trace",
            "st_goto_debug": "_handle_debug",
            "st_goto_settings": "_handle_settings_hub",
        }
        if cb_data in _NAV:
            await self._answer(cb_id, "")
            method_name = _NAV[cb_data]
            method = getattr(self.channel, method_name, None)
            if method:
                try:
                    if cb_data == "st_goto_model":
                        # _handle_models_command accepts message_id — pass it for in-place edit
                        await method(chat_id, user_id, message_id=message_id)
                    elif cb_data == "st_goto_trace":
                        # _handle_trace has no message_id param
                        await method(chat_id, user_id)
                    elif cb_data == "st_goto_focus":
                        # _handle_mode signature: (chat_id, text="", user_id=0)
                        await method(chat_id, "", user_id=user_id)
                    else:
                        try:
                            await method(
                                chat_id,
                                user_id,
                                is_group,
                                message_id=message_id,
                            )
                        except TypeError as exc:
                            err = str(exc)
                            signature_mismatch = (
                                "unexpected keyword argument" in err
                                or "positional argument" in err
                                or "required positional argument" in err
                            )
                            if signature_mismatch:
                                await method(chat_id)
                            else:
                                raise
                except Exception as exc:
                    logger.debug("Nav callback %s failed: %s", cb_data, exc)
            return

        if cb_data in _TOGGLE:
            field = _TOGGLE[cb_data]
            setattr(session, field, not getattr(session, field, True))
        elif cb_data in _SELECT:
            field, value = _SELECT[cb_data]
            setattr(session, field, value)
        else:
            await self._answer(cb_id, _i18n.t("tg.kbd.unknown_setting"))
            return

        # Persist
        try:
            sm._save_session(session)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Exception suppressed: %s", exc)  # best-effort; failure is non-critical

        toast = _TOAST.get(cb_data, lambda _: "✅ Updated")(session)
        await self._answer(cb_id, toast)

        # Refresh the settings message in-place
        keyboard_rows = build_audio_keyboard(session)
        try:
            await self.channel._api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": _audio_header_text(session),
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": keyboard_rows},
                },
            )
        except Exception as exc:
            logger.debug("Audio settings refresh failed: %s", exc)

    async def _handle_new_ideas_callback(
        self,
        cb_id: str,
        chat_id: int,
        message_id: int,
        user_id: int,
        entry: "CallbackEntry",
    ) -> None:
        """
        Re-generate the contextual explore buttons (questions + action prompts)
        and edit only the reply_markup of the original message in-place.
        The response text is never touched.
        """
        await self._answer(cb_id, _i18n.t("tg.kbd.gen_ideas"))
        try:
            prompt = _NEW_IDEAS_PROMPT.format(
                user_message=entry.user_message,
                ai_response=entry.ai_response[:2000],
            )
            raw = await self._get_ai_response(prompt, user_id)
            if not raw:
                return

            _, new_qs = extract_explore_questions(raw)
            if not new_qs:
                # Fallback: try to parse a bare pipe-separated line
                candidates = [q.strip() for q in raw.split("|") if q.strip()]
                if candidates:
                    new_qs = candidates[:_EXPLORE_Q_MAX]

            if not new_qs:
                return

            # Rebuild the full keyboard (row1 action buttons + new explore rows)
            builder = ResponseKeyboardBuilder(self.store)
            new_keyboard = builder.build(
                ai_response=entry.ai_response,
                user_message=entry.user_message,
                message_id=message_id,
                explore_questions=new_qs,
            )

            # Edit only the reply_markup — the message text is unchanged
            edit_markup = getattr(self.channel, "edit_message_reply_markup", None)
            if edit_markup:
                await edit_markup(chat_id, message_id, new_keyboard)
            else:
                logger.warning("edit_message_reply_markup not available on channel")
        except Exception as exc:
            logger.warning("new_ideas callback error: %s", exc)

    async def _handle_dig_deeper_callback(
        self,
        cb_id: str,
        chat_id: int,
        user_id: int,
        cb_key: str,
        entry: "CallbackEntry",
    ) -> None:
        """
        Run the LLM with _DIG_DEEPER_PROMPT, extract an AI-generated follow-up
        question from the response (via _FOLLOWUP_EXTRACT_RE), strip the marker
        line from the displayed text, and attach an ↗️ Ask this button.
        """
        async with self._single_flight(("dig_deeper", chat_id, user_id, cb_key)) as may_run:
            if not may_run:
                # This one POSTS a message, so a double-tap is two LLM calls and two
                # answers in the chat -- not a harmless repeat.
                await self._answer(cb_id, _i18n.t("tg.kbd.already_deeper"))
                return
            await self._answer(cb_id, _i18n.t("tg.kbd.going_deeper"))
            await self._dig_deeper(chat_id, user_id, cb_key, entry)

    async def _dig_deeper(
        self, chat_id: int, user_id: int, cb_key: str, entry: "CallbackEntry"
    ) -> None:
        """The body of the dig-deeper callback, once it is cleared to run."""
        typing_task = asyncio.create_task(self.channel._keep_typing(chat_id))
        try:
            prompt = _DIG_DEEPER_PROMPT.format(
                user_message=entry.user_message,
                ai_response=entry.ai_response[:2500],
            )
            response = await self._get_ai_response(prompt, user_id)
            if not response:
                await self.channel.send_message(chat_id, _i18n.t("tg.kb.deeper_failed"))
                return

            # Extract and strip the follow-up question from the response.
            followup_question: str | None = None
            display_response, explore_qs = extract_explore_questions(response)
            match = _FOLLOWUP_EXTRACT_RE.search(display_response)
            if match:
                followup_question = match.group(1).strip()
                display_response = display_response[: match.start()].rstrip()

            # Build keyboard from the expanded response.
            builder = ResponseKeyboardBuilder(self.store)
            keyboard = builder.build(
                ai_response=display_response,
                user_message=entry.user_message,
                message_id=0,
                explore_questions=explore_qs,
            )

            # Append ↗️ Ask this button if a follow-up question was extracted.
            if followup_question:
                followup_cb = _FOLLOWUP_CB_PREFIX + cb_key
                if len(followup_cb) <= MAX_CALLBACK_DATA:
                    self.store.put(
                        _FOLLOWUP_STORE_PREFIX + cb_key,
                        followup_question,
                    )
                    followup_row = [
                        styled(
                            {"text": _i18n.t("tg.kbd.btn_ask_this"), "callback_data": followup_cb},
                            STYLE_PRIMARY,
                        )
                    ]
                    # `keyboard` is a BARE list-of-rows from builder.build() (or None),
                    # which send_message wraps as {"inline_keyboard": keyboard}. Append
                    # the row to the list — building a dict here double-wrapped it →
                    # Telegram 400 "inline_keyboard must be of type Array".
                    keyboard = [*keyboard, followup_row] if keyboard else [followup_row]

            await self.channel.send_message(chat_id, display_response, keyboard=keyboard)
        finally:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError as exc:
                logger.debug("Exception suppressed (typing task cancelled): %s", exc)

    async def _handle_ask_followup_callback(
        self,
        cb_id: str,
        chat_id: int,
        user_id: int,
        followup_key: str,
    ) -> None:
        """
        Retrieve the stored follow-up question and route it through on_message()
        as if the user typed it, then send the result back to the chat.
        """
        question = self.store.get(followup_key)
        if not question:
            await self._answer(cb_id, _i18n.t("tg.kbd.question_expired"))
            return

        async with self._single_flight(("ask_followup", chat_id, user_id, followup_key)) as may_run:
            if not may_run:
                await self._answer(cb_id, _i18n.t("tg.kbd.already_answering"))
                return
            await self._answer(cb_id, f"💭 {button_label(str(question), 60)}")
            await self._ask_followup(chat_id, user_id, question)

    async def _ask_followup(self, chat_id: int, user_id: int, question: object) -> None:
        """The body of the follow-up callback, once it is cleared to run.

        Behaves like a message the user typed: a "thinking" bubble appears at once and is
        edited INTO the answer, which gets the same finishing as any reply — the
        EXPLORE_Q marker becomes buttons (it used to be printed raw), long or block-rich
        answers take the normal multi-message path. The prompt asks for new follow-ups,
        so a tapped suggestion offers its own.
        """
        q = str(question)
        lang = _reply_language(q)
        header_html = f"💭 <i>{_html_escape(button_label(q, 80))}</i>"
        placeholder_id: int | None = None
        try:
            ph = await self.channel.send_message(chat_id, header_html, parse_mode="HTML")
            placeholder_id = (ph or {}).get("message_id") if isinstance(ph, dict) else None
        except Exception as exc:  # noqa: BLE001 — a missing bubble must not lose the answer
            logger.debug("follow-up placeholder failed: %s", exc)

        # Live progress in the bubble, as a typed deep message gets: the tapped
        # question stays on top and "💭 Thinking…" / "⚙️ Running a command…" changes
        # under it. Without this a tap that runs tools sat silent for 90 s (2026-10-16).
        progress = self._followup_progress(chat_id, user_id, placeholder_id, header_html)
        sink = progress.on_event if progress is not None else None

        typing_task = asyncio.create_task(self.channel._keep_typing(chat_id))
        try:
            # The suffix tells the model to end with EXPLORE_Q; the conversation
            # must record only the question the operator actually tapped —
            # raw_user_message keeps the instruction out of durable history.
            response = await self._get_ai_response(
                q + _explore_suffix(), user_id, status_sink=sink, raw_user_message=q
            )
        finally:
            typing_task.cancel()
            try:
                await typing_task
            except asyncio.CancelledError as exc:
                logger.debug("Exception suppressed (typing task cancelled): %s", exc)

        if not response:
            failed = _i18n.t_in(lang, "tg.kb.followup_failed")
            edit = getattr(self.channel, "edit_message", None)
            if placeholder_id is not None and edit is not None:
                await edit(chat_id, placeholder_id, failed, parse_mode=None)
            else:
                await self.channel.send_message(chat_id, failed)
            return
        if progress is not None and progress.debug:
            try:
                response = response + progress.build_debug_block_md()
            except Exception as exc:  # noqa: BLE001 — the X-ray is never load-bearing
                logger.debug("follow-up debug block skipped: %s", exc)
        await self._deliver_reply(chat_id, user_id, placeholder_id, response, original_text=q)

    def _followup_progress(
        self, chat_id: int, user_id: int, placeholder_id: int | None, header_html: str
    ) -> Any:
        """A progress renderer that edits the follow-up bubble in place, or None.

        It adopts the already-sent placeholder instead of creating its own bubble, so
        the answer is still edited into that one message. Best-effort: no bubble, or
        a renderer that fails to build, just means no live status line.
        """
        if placeholder_id is None:
            return None
        try:
            from navig.gateway.channels.telegram_progress import TelegramProgressRenderer

            is_debug = getattr(self.channel, "_is_debug_mode", None)
            progress = TelegramProgressRenderer(
                self.channel,
                chat_id,
                own_bubble=True,
                debug=bool(is_debug(user_id)) if callable(is_debug) else False,
                header_html=header_html,
            )
            progress.message_id = placeholder_id
            return progress
        except Exception as exc:  # noqa: BLE001
            logger.debug("follow-up progress renderer skipped: %s", exc)
            return None

    async def _deliver_reply(
        self,
        chat_id: int,
        user_id: int,
        placeholder_id: int | None,
        response: str,
        *,
        original_text: str,
    ) -> None:
        """Turn the placeholder into the finished reply the way a typed message is
        finished; fall back to a plain send when the channel lacks those paths."""
        finalize = getattr(self.channel, "_finalize_streamed_message", None)
        send_response = getattr(self.channel, "_send_response", None)
        if placeholder_id is not None and finalize is not None:
            if await finalize(
                chat_id, placeholder_id, response, original_text=original_text, user_id=user_id
            ):
                return
            try:
                await self.channel.delete_message(chat_id, placeholder_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug("follow-up placeholder delete failed: %s", exc)
            placeholder_id = None
        if send_response is not None:
            await send_response(chat_id, response, original_text=original_text, user_id=user_id)
            return
        text, explore_qs = extract_explore_questions(response)
        keyboard = ResponseKeyboardBuilder(self.store).build(
            ai_response=text, user_message=original_text, message_id=0, explore_questions=explore_qs
        )
        edit = getattr(self.channel, "edit_message", None)
        if placeholder_id is not None and edit is not None:
            if await edit(chat_id, placeholder_id, text, keyboard=keyboard):
                return
        await self.channel.send_message(chat_id, text, keyboard=keyboard)

    async def _handle_webfetch_callback(
        self,
        cb_id: str,
        chat_id: int,
        user_id: int,
        url_key: str,
    ) -> None:
        """Fetch the stored URL, summarize it with the LLM, and post the result.

        This is the real capability behind a "🔎 Read <site>" button — the tool the
        conversational tier lacks, delivered on demand so the bot never has to say
        "can't access web directly"."""
        payload = self.store.get(url_key)
        if not payload:
            await self._answer(cb_id, _i18n.t("tg.kbd.link_expired"))
            return

        from urllib.parse import urlparse

        # Payload is {"url", "query"}; tolerate the legacy plain-string form too.
        if isinstance(payload, dict):
            url = str(payload.get("url") or "")
            query = str(payload.get("query") or "").strip()
        else:
            url, query = str(payload), ""
        if not url:
            await self._answer(cb_id, _i18n.t("tg.kbd.link_expired"))
            return
        domain = (urlparse(url).netloc or url).replace("www.", "")
        await self._answer(cb_id, _i18n.t("tg.kbd.reading_site", domain=domain))

        # Summary cache: a re-tap of the same (url, query) — common now that the
        # summary offers sibling sources to hop between — returns the prior answer
        # instantly, skipping the web fetch + LLM call. Keyed by (url, query) since
        # the same page answered against a different question is a different summary.
        # Scoped to (chat, user) too: the body comes from the user-scoped route (their
        # session, persona, language), so it must never be served to someone else.
        sum_key = _WEBFETCH_SUMMARY_PREFIX + _short_hash(
            f"{chat_id}\x00{user_id}\x00{url}\x00{query}", 16
        )
        _cached = self.store.get(sum_key)
        cached_body = _cached.get("body") if isinstance(_cached, dict) else None

        # No typing indicator when we already have the answer (it's instant).
        typing_task = (
            None if cached_body else asyncio.create_task(self.channel._keep_typing(chat_id))
        )
        try:
            if cached_body:
                body = cached_body
            else:
                # Two-stage: plain HTTP, then a headless browser for JS-rendered
                # (SPA) pages the HTTP fetch can't read. This is what lets 🔎 Read
                # work on React/Vue/Next sites instead of "no readable content".
                text, page_title, method = await _read_url_content(url, max_chars=6000)
                if not text:
                    await self.channel.send_message(
                        chat_id,
                        _i18n.t("tg.kb.read_failed", domain=domain),
                        parse_mode="HTML",
                    )
                    return

                title = (page_title or domain).strip()
                ask = (
                    _WEBFETCH_ASK_WITH_QUERY.format(query=query[:300])
                    if query
                    else _WEBFETCH_ASK_GENERIC
                )
                prompt = _WEBFETCH_SUMMARY_PROMPT.format(
                    url=url, title=title, ask=ask, content=text[:6000]
                )
                summary = await self._get_ai_response(prompt, user_id)
                body = (summary or "").strip() or text[:1500].strip()
                # A partial read is worth showing once, not worth remembering as the answer.
                if body and not method.startswith("partial"):
                    self.store.put(sum_key, {"body": body}, ttl=_WEBFETCH_SUMMARY_TTL)

            # Link out to the real page (a URL button, not a callback).
            open_row = [{"text": _i18n.t("tg.kbd.open_site", domain=domain)[:40], "url": url}]
            keyboard = [open_row]
            # Offer the OTHER sources from the same search right here, so the user can
            # read the next one without scrolling back to the original message. Each
            # sibling button carries the same set, so the chain keeps working.
            siblings = payload.get("siblings") if isinstance(payload, dict) else None
            if siblings:
                more: list[dict] = []
                for s in siblings:
                    if not s or s == url:
                        continue
                    b = build_read_site_button(
                        s, store=self.store, compact=True, query=query, siblings=siblings
                    )
                    if b:
                        more.append(b)
                    if len(more) >= 2:  # keep the row tidy
                        break
                if more:
                    keyboard.append(more)
            await self.channel.send_message(chat_id, body, keyboard=keyboard)
        except Exception as exc:  # noqa: BLE001
            logger.error("web_fetch callback failed: %s", exc)
            await self.channel.send_message(
                chat_id, _i18n.t("tg.kbd.read_failed", domain=domain), parse_mode="HTML"
            )
        finally:
            if typing_task is not None:
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError as exc:
                    logger.debug("Exception suppressed (typing task cancelled): %s", exc)

    async def _get_ai_response(
        self, prompt: str, user_id: int, *, status_sink: Any = None,
        raw_user_message: str | None = None,
    ) -> str | None:
        if self.channel.on_message:
            metadata: dict[str, Any] = {"chat_id": 0, "user_id": user_id}
            if status_sink is not None:
                # channel_router fans the agent's StatusEvents into this sink.
                metadata["_status_sink"] = status_sink
            if raw_user_message:
                # The model-visible prompt may carry enrichment (the explore suffix)
                # that must NOT be persisted as what the operator typed —
                # channel_router reads this key into agent._raw_user_message and the
                # conversation records that instead (incident 2026-10-22).
                metadata["raw_user_message"] = raw_user_message
            try:
                return await self.channel.on_message(
                    channel="telegram",
                    user_id=str(user_id),
                    message=prompt,
                    metadata=metadata,
                )
            except Exception as e:
                logger.error("AI callback failed: %s", e)
        return None
