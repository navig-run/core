"""
Telegram Markdown Formatter — navig gateway channel module.

Converts standard Markdown (headings, lists, hr, blockquotes, bold/italic)
to Telegram-compatible Unicode markup via a deterministic regex pipeline.

No LLM calls — all transformations are single-pass regex substitutions.

Per-user preferences (heading symbols, bullet style, output format) are
persisted in a lightweight SQLite store (`formatter.db`) using the shared
``navig.storage.engine.Engine``.

Usage::

    from navig.gateway.channels.telegram_formatter import MarkdownFormatter, FormatterStore

    store = FormatterStore()
    prefs = store.get(user_id=123)
    formatter = MarkdownFormatter()
    output = formatter.convert("# Hello\\n- item\\n---", prefs)
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any

from navig.core.i18n import t as _t

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────
# Symbol pool (user-selectable per heading level)
# ─────────────────────────────────────────────────────────────────

SYMBOL_POOL: list[str] = [
    "■",
    "◼",
    "▪",
    "▪️",
    "▫",
    "▫️",
    "◻",
    "◾",
    "◽",
    "🔹",
    "🔸",
    "🔶",
    "🔷",
    "•",
    "◼️",
    "˙",
    "∘",
    "·",
]

# Default heading symbols matching the spec table
_DEFAULT_H1 = "■"
_DEFAULT_H2 = "◼"
_DEFAULT_H3 = "▪️"
_DEFAULT_H4 = "▫️"
_DEFAULT_BULLET = "•"
_DEFAULT_BLOCKQUOTE = "❝"
_DEFAULT_HR = "─────────────"

# Numbered list style options
NUMBERED_STYLE_EMOJI = "emoji"  # 1️⃣ 2️⃣ …
NUMBERED_STYLE_PLAIN = "plain"  # 1. 2. …
NUMBERED_STYLE_ROMAN = "roman"  # i. ii. …

OUTPUT_FORMAT_MDV2 = "mdv2"
OUTPUT_FORMAT_PLAIN = "plain"
OUTPUT_FORMAT_HTML = "html"

_EMOJI_DIGITS: dict[int, str] = {
    1: "1️⃣",
    2: "2️⃣",
    3: "3️⃣",
    4: "4️⃣",
    5: "5️⃣",
    6: "6️⃣",
    7: "7️⃣",
    8: "8️⃣",
    9: "9️⃣",
    10: "🔟",
}
_ROMAN: list[tuple[int, str]] = [
    (1000, "m"),
    (900, "cm"),
    (500, "d"),
    (400, "cd"),
    (100, "c"),
    (90, "xc"),
    (50, "l"),
    (40, "xl"),
    (10, "x"),
    (9, "ix"),
    (5, "v"),
    (4, "iv"),
    (1, "i"),
]


def _to_roman(n: int) -> str:
    result = ""
    for val, sym in _ROMAN:
        while n >= val:
            result += sym
            n -= val
    return result


# ─────────────────────────────────────────────────────────────────
# FormatterPrefs dataclass
# ─────────────────────────────────────────────────────────────────


@dataclass
class FormatterPrefs:
    """Per-user formatting preferences."""

    h1_symbol: str = _DEFAULT_H1
    h2_symbol: str = _DEFAULT_H2
    h3_symbol: str = _DEFAULT_H3
    h4_symbol: str = _DEFAULT_H4
    bullet_style: str = _DEFAULT_BULLET
    numbered_style: str = NUMBERED_STYLE_EMOJI  # emoji | plain | roman
    output_format: str = OUTPUT_FORMAT_PLAIN  # plain | mdv2 | html
    blockquote_symbol: str = _DEFAULT_BLOCKQUOTE
    hr_symbol: str = _DEFAULT_HR

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> FormatterPrefs:
        try:
            data = json.loads(raw)
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        except Exception:
            return cls()


# ─────────────────────────────────────────────────────────────────
# FormatterStore — SQLite persistence via navig Engine
# ─────────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS formatter_prefs (
    user_id    INTEGER PRIMARY KEY,
    prefs_json TEXT    NOT NULL,
    updated_at REAL    NOT NULL DEFAULT 0
);
"""


class FormatterStore:
    """
    Lightweight SQLite store for per-user FormatterPrefs.

    Uses the shared ``navig.storage.engine.Engine`` if available;
    falls back to a plain ``sqlite3`` connection so the module is
    usable even when navig-core is not fully installed.
    """

    def __init__(self, db_path: str | None = None):
        from navig.platform.paths import data_dir

        if db_path is None:
            runtime_dir = data_dir()
            runtime_dir.mkdir(parents=True, exist_ok=True)
            db_path = str(runtime_dir / "formatter.db")
        self._db_path = db_path
        self._ensure_schema()

    def _connect(self):
        try:
            from navig.storage.engine import Engine

            return Engine().connect(self._db_path)
        except Exception:
            import sqlite3

            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            conn.execute("PRAGMA busy_timeout=5000")  # wait for a lock, don't error instantly
            return conn

    def _ensure_schema(self) -> None:
        try:
            conn = self._connect()
            conn.execute(_SCHEMA)
            conn.commit()
        except Exception as exc:
            logger.warning("FormatterStore schema init failed: %s", exc)

    def get(self, user_id: int) -> FormatterPrefs:
        """Return stored prefs for *user_id*, or defaults if not set."""
        try:
            conn = self._connect()
            cur = conn.execute(
                "SELECT prefs_json FROM formatter_prefs WHERE user_id = ?", (user_id,)
            )
            row = cur.fetchone()
            if row:
                return FormatterPrefs.from_json(row[0])
        except Exception as exc:
            logger.warning("FormatterStore.get failed: %s", exc)
        return FormatterPrefs()

    def save(self, user_id: int, prefs: FormatterPrefs) -> bool:
        """Persist *prefs* for *user_id* (upsert). False when it did not persist, so a
        caller never reports a change that the next ``get`` will not see."""
        try:
            conn = self._connect()
            conn.execute(
                """
                INSERT INTO formatter_prefs (user_id, prefs_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    prefs_json = excluded.prefs_json,
                    updated_at = excluded.updated_at
                """,
                (user_id, prefs.to_json(), time.time()),
            )
            conn.commit()
        except Exception as exc:
            logger.warning("FormatterStore.save failed: %s", exc)
            return False
        return True


_formatter_store: FormatterStore | None = None
_formatter_store_lock = threading.Lock()


def get_formatter_store() -> FormatterStore:
    global _formatter_store
    if _formatter_store is None:
        with _formatter_store_lock:
            if _formatter_store is None:
                _formatter_store = FormatterStore()
    return _formatter_store


# ─────────────────────────────────────────────────────────────────
# MarkdownFormatter — deterministic conversion pipeline
# ─────────────────────────────────────────────────────────────────

# Regex patterns (compiled once at module load)
_RE_FENCE = re.compile(r"```[\s\S]*?```")
_RE_H4 = re.compile(r"^#### (.+)$", re.MULTILINE)
_RE_H3 = re.compile(r"^### (.+)$", re.MULTILINE)
_RE_H2 = re.compile(r"^## (.+)$", re.MULTILINE)
_RE_H1 = re.compile(r"^# (.+)$", re.MULTILINE)
_RE_HR = re.compile(r"^(?:---|\*\*\*|___)\s*$", re.MULTILINE)
_RE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_RE_ITALIC_UNDER = re.compile(r"(?<!\w)_(.+?)_(?!\w)")
_RE_BLOCKQUOTE = re.compile(r"^> (.+)$", re.MULTILINE)
_RE_NUMBERED = re.compile(r"^(\d+)\. (.+)$", re.MULTILINE)
_RE_BULLET = re.compile(r"^[ \t]*[-*] (.+)$", re.MULTILINE)


class MarkdownFormatter:
    """
    Convert standard Markdown text to Telegram-compatible output.

    Pipeline order (each step is a single-pass regex substitution):
      1. Extract + protect fenced code blocks
      2. Headings H4 → H1 (bottom-up to avoid partial matches)
      3. Horizontal rules
      4. Blockquotes
      5. Bold / italic (passthrough for Telegram MarkdownV2 / HTML)
      6. Numbered lists
      7. Bullet lists
      8. Restore fenced code blocks
    """

    def convert(self, text: str, prefs: FormatterPrefs | None = None) -> str:
        """Convert *text* to Telegram-formatted output."""
        if prefs is None:
            prefs = FormatterPrefs()

        # -- Step 1: protect fenced code blocks ----------------------------
        fences: list[str] = []

        def _stash_fence(m: re.Match) -> str:  # type: ignore[type-arg]
            fences.append(m.group(0))
            return f"\x00FENCE{len(fences) - 1}\x00"

        text = _RE_FENCE.sub(_stash_fence, text)

        # -- Step 2: headings (H4 first to avoid matching H4 as H3) --------
        text = _RE_H4.sub(lambda m: f"{prefs.h4_symbol} {m.group(1)}", text)
        text = _RE_H3.sub(lambda m: f"{prefs.h3_symbol} {m.group(1)}", text)
        text = _RE_H2.sub(lambda m: f"{prefs.h2_symbol} {m.group(1)}", text)
        text = _RE_H1.sub(
            lambda m: f"{prefs.h1_symbol} {m.group(1).upper()}",
            text,
        )

        # -- Step 3: horizontal rules ---------------------------------------
        text = _RE_HR.sub(prefs.hr_symbol, text)

        # -- Step 4: blockquotes -------------------------------------------
        text = _RE_BLOCKQUOTE.sub(lambda m: f"{prefs.blockquote_symbol} {m.group(1)}", text)

        # -- Step 5: bold / italic -----------------------------------------
        if prefs.output_format == OUTPUT_FORMAT_HTML:
            text = _RE_BOLD.sub(r"<b>\1</b>", text)
            text = _RE_ITALIC_UNDER.sub(r"<i>\1</i>", text)
        else:
            # Telegram MarkdownV2 and plain both use *bold* / _italic_
            text = _RE_BOLD.sub(r"*\1*", text)
            # _italic_ stays as-is (already Telegram-compatible)

        # -- Step 6: numbered lists ----------------------------------------
        _counter: list[int] = [0]

        def _replace_num(m: re.Match) -> str:  # type: ignore[type-arg]
            n = int(m.group(1))
            _counter[0] = n
            content = m.group(2)
            if prefs.numbered_style == NUMBERED_STYLE_EMOJI:
                symbol = _EMOJI_DIGITS.get(n, f"{n}.")
                return f"{symbol} {content}"
            if prefs.numbered_style == NUMBERED_STYLE_ROMAN:
                return f"{_to_roman(n)}. {content}"
            return f"{n}. {content}"

        text = _RE_NUMBERED.sub(_replace_num, text)

        # -- Step 7: bullet lists ------------------------------------------
        text = _RE_BULLET.sub(lambda m: f"{prefs.bullet_style} {m.group(1)}", text)

        # -- Step 8: restore fenced code blocks ----------------------------
        for idx, block in enumerate(fences):
            text = text.replace(f"\x00FENCE{idx}\x00", block)

        return text

    def convert_chunked(
        self, text: str, prefs: FormatterPrefs | None = None, max_chars: int = 4096
    ) -> list[str]:
        """
        Convert and split into Telegram-safe chunks (≤ *max_chars* each).

        Split points are paragraph boundaries; hard-splits only when a
        single paragraph exceeds *max_chars*.
        """
        converted = self.convert(text, prefs)
        if len(converted) <= max_chars:
            return [converted]

        chunks: list[str] = []
        current = ""
        for paragraph in converted.split("\n\n"):
            block = paragraph + "\n\n"
            if len(current) + len(block) > max_chars:
                if current:
                    chunks.append(current.rstrip())
                    current = ""
                if len(block) > max_chars:
                    # Hard-split oversized block
                    for i in range(0, len(block), max_chars):
                        chunks.append(block[i : i + max_chars])
                    continue
            current += block
        if current.strip():
            chunks.append(current.rstrip())
        return chunks


# ─────────────────────────────────────────────────────────────────
# Settings keyboard helpers
# ─────────────────────────────────────────────────────────────────


def build_formatter_settings_keyboard(
    prefs: FormatterPrefs,
) -> list[list[dict]]:
    """
    Build an inline keyboard for the /format settings panel.

    Returns a list-of-lists-of-dicts suitable for Telegram's
    ``reply_markup.inline_keyboard``.
    """
    rows: list[list[dict]] = []

    # Row: Heading symbols
    rows.append(
        [
            {"text": _t("tg.fmt.heading", level="1", symbol=prefs.h1_symbol), "callback_data": "fmt:h1"},
            {"text": _t("tg.fmt.heading", level="2", symbol=prefs.h2_symbol), "callback_data": "fmt:h2"},
            {"text": _t("tg.fmt.heading", level="3", symbol=prefs.h3_symbol), "callback_data": "fmt:h3"},
            {"text": _t("tg.fmt.heading", level="4", symbol=prefs.h4_symbol), "callback_data": "fmt:h4"},
        ]
    )

    # Row: Bullet + numbered style
    rows.append(
        [
            {"text": _t("tg.fmt.bullet", value=prefs.bullet_style), "callback_data": "fmt:bullet"},
            {"text": _t("tg.fmt.nums", value=prefs.numbered_style), "callback_data": "fmt:nums"},
        ]
    )

    # Row: Output format
    fmt_labels = {
        OUTPUT_FORMAT_PLAIN: _t("tg.fmt.plain"),
        OUTPUT_FORMAT_MDV2: "✏️ MDv2",
        OUTPUT_FORMAT_HTML: "🌐 HTML",
    }
    rows.append(
        [
            {
                "text": _t("tg.fmt.format", value=fmt_labels.get(prefs.output_format, prefs.output_format)),
                "callback_data": "fmt:outfmt",
            },
            {"text": _t("tg.fmt.done"), "callback_data": "fmt:done"},
        ]
    )

    return rows


def build_symbol_picker_keyboard(heading_level: str, current: str) -> list[list[dict]]:
    """
    Build a symbol picker keyboard for heading level *heading_level*
    (``h1`` / ``h2`` / ``h3`` / ``h4``).
    """
    rows: list[list[dict]] = []
    row: list[dict] = []
    for sym in SYMBOL_POOL:
        marker = "✓ " if sym == current else ""
        row.append(
            {
                "text": f"{marker}{sym}",
                "callback_data": f"fmt:sym:{heading_level}:{sym}",
            }
        )
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": _t("tg.fmt.back"), "callback_data": "fmt:back"}])
    return rows


def build_bullet_picker_keyboard(current: str) -> list[list[dict]]:
    """Pick bullet style from a compact set."""
    options = ["•", "▪", "◾", "🔹", "▸", "›", "—"]
    row = []
    for opt in options:
        marker = "✓ " if opt == current else ""
        row.append({"text": f"{marker}{opt}", "callback_data": f"fmt:bul:{opt}"})
    return [row, [{"text": _t("tg.fmt.back"), "callback_data": "fmt:back"}]]


def build_numbered_picker_keyboard(current: str) -> list[list[dict]]:
    options = [
        (NUMBERED_STYLE_EMOJI, _t("tg.fmt.num_emoji")),
        (NUMBERED_STYLE_PLAIN, _t("tg.fmt.num_plain")),
        (NUMBERED_STYLE_ROMAN, _t("tg.fmt.num_roman")),
    ]
    row = [
        {
            "text": ("✓ " if val == current else "") + label,
            "callback_data": f"fmt:numstyle:{val}",
        }
        for val, label in options
    ]
    return [row, [{"text": _t("tg.fmt.back"), "callback_data": "fmt:back"}]]


def build_outfmt_picker_keyboard(current: str) -> list[list[dict]]:
    options = [
        (OUTPUT_FORMAT_PLAIN, _t("tg.fmt.plain")),
        (OUTPUT_FORMAT_MDV2, "✏️ MdV2"),
        (OUTPUT_FORMAT_HTML, "🌐 HTML"),
    ]
    row = [
        {
            "text": ("✓ " if val == current else "") + label,
            "callback_data": f"fmt:of:{val}",
        }
        for val, label in options
    ]
    return [row, [{"text": _t("tg.fmt.back"), "callback_data": "fmt:back"}]]


# ─────────────────────────────────────────────────────────────────
# Callback routing for the /format settings card
# ─────────────────────────────────────────────────────────────────

CALLBACK_PREFIX = "fmt:"

#: The toast when a setter could not persist. The card is NOT redrawn: showing the
#: new value would claim a change the next /format will not use.
_SAVE_FAILED = "Couldn't save — try again"

#: Heading level -> the FormatterPrefs field it writes. An explicit table, NEVER
#: `setattr(prefs, f"{level}_symbol", …)`: `level` arrives from a callback payload,
#: and building an attribute name out of remote input is how a dataclass grows a
#: field nothing reads.
_LEVEL_FIELD: dict[str, str] = {
    "h1": "h1_symbol",
    "h2": "h2_symbol",
    "h3": "h3_symbol",
    "h4": "h4_symbol",
}

#: The bullet options `build_bullet_picker_keyboard` actually offers. Kept beside it
#: so a value that is not on the keyboard cannot be written by a hand-made payload.
BULLET_OPTIONS: tuple[str, ...] = ("•", "▪", "◾", "🔹", "▸", "›", "—")

SETTINGS_TEXT_KEY = "tg.fmt.settings_text"


async def handle_fmt_callback(
    channel: Any,
    cb_data: str,
    chat_id: int,
    message_id: int,
    user_id: int | None,
) -> str:
    """Handle one `fmt:` tap. Returns the toast; the caller answers it.

    These buttons were emitted by five builders and routed by NOTHING -- every tap
    fell through `CallbackHandler.handle` to `self.store.get(cb_data)`, missed, and
    answered "Button expired". `FormatterStore.save` had never been called from
    anywhere, so a preference could not persist even if the buttons had worked.

    Answering AFTER the write (the caller's job) is deliberate: the toast is the only
    confirmation the operator gets that the change landed.
    """
    if user_id is None:
        # Prefs are keyed by user. Writing under a synthetic 0 would silently mix
        # two people's settings together.
        return _t("tg.fmt.toast_no_save")

    store = get_formatter_store()
    prefs = store.get(user_id)
    rest = cb_data[len(CALLBACK_PREFIX):]

    async def _edit(keyboard: list[list[dict]]) -> None:
        await channel._api_call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": _t(SETTINGS_TEXT_KEY),
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )

    async def _picker(keyboard: list[list[dict]]) -> None:
        await channel._api_call(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": {"inline_keyboard": keyboard},
            },
        )

    # ── open a picker ────────────────────────────────────────────────────────
    if rest in _LEVEL_FIELD:
        await _picker(build_symbol_picker_keyboard(rest, getattr(prefs, _LEVEL_FIELD[rest])))
        return ""
    if rest == "bullet":
        await _picker(build_bullet_picker_keyboard(prefs.bullet_style))
        return ""
    if rest == "nums":
        await _picker(build_numbered_picker_keyboard(prefs.numbered_style))
        return ""
    if rest == "outfmt":
        await _picker(build_outfmt_picker_keyboard(prefs.output_format))
        return ""

    # ── set a value, persist, return to the card ─────────────────────────────
    if rest.startswith("sym:"):
        _, _, tail = rest.partition("sym:")
        level, _, symbol = tail.partition(":")
        field = _LEVEL_FIELD.get(level)
        if field is None or symbol not in SYMBOL_POOL:
            return _t("tg.fmt.toast_bad_symbol")
        setattr(prefs, field, symbol)
        if not store.save(user_id, prefs):
            return _SAVE_FAILED
        await _edit(build_formatter_settings_keyboard(prefs))
        return f"{level.upper()} → {symbol}"

    if rest.startswith("bul:"):
        value = rest[len("bul:"):]
        if value not in BULLET_OPTIONS:
            return _t("tg.fmt.toast_bad_bullet")
        prefs.bullet_style = value
        if not store.save(user_id, prefs):
            return _SAVE_FAILED
        await _edit(build_formatter_settings_keyboard(prefs))
        return _t("tg.fmt.toast_bullet", value=value)

    if rest.startswith("numstyle:"):
        value = rest[len("numstyle:"):]
        if value not in (NUMBERED_STYLE_EMOJI, NUMBERED_STYLE_PLAIN, NUMBERED_STYLE_ROMAN):
            return _t("tg.fmt.toast_bad_numbering")
        prefs.numbered_style = value
        if not store.save(user_id, prefs):
            return _SAVE_FAILED
        await _edit(build_formatter_settings_keyboard(prefs))
        return _t("tg.fmt.toast_numbering", value=value)

    if rest.startswith("of:"):
        value = rest[len("of:"):]
        if value not in (OUTPUT_FORMAT_PLAIN, OUTPUT_FORMAT_MDV2, OUTPUT_FORMAT_HTML):
            return _t("tg.fmt.toast_bad_output")
        prefs.output_format = value
        if not store.save(user_id, prefs):
            return _SAVE_FAILED
        await _edit(build_formatter_settings_keyboard(prefs))
        return _t("tg.fmt.toast_output", value=value)

    # ── navigation ───────────────────────────────────────────────────────────
    if rest == "back":
        await _edit(build_formatter_settings_keyboard(prefs))
        return ""
    if rest == "done":
        await channel._api_call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": _t("tg.fmt.saved"),
                "parse_mode": "HTML",
                "reply_markup": {"inline_keyboard": []},
            },
        )
        return _t("tg.fmt.toast_saved")

    # An unrecognised payload is inert, never a crash: an old card from a previous
    # release must not raise inside the callback router.
    return ""
