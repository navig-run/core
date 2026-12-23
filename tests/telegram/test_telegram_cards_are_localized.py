"""No Telegram card may answer the operator in English — for EVERY card module.

Three times in one session the same defect shipped in a different module: a card
surface built its strings as English literals on an install whose language is
Russian. Each time it was invisible for the same reason — the guards that existed
each named ONE module (`habit`, `todo`, `extensions`), so a module with no
translator at all is the one shape none of them can see.

This guard is scoped by SHAPE, not by a list: it discovers every module under
`navig/telegram/` that sends a message or builds a button. A card module added
tomorrow is covered the day it gets its first `send_message`, with nobody
remembering to add it here — the same reason `pluginDirs()` discovers plugins
instead of enumerating them.

**It reads the SOURCE, not a render.** These strings sit behind live network calls,
a downloader and ffmpeg; a render probe would need all of it mocked and would still
only reach the branches the mocks allowed. The property is structural — *no string
literal reaches a send call or a button* — and the AST asserts it over every module
at once, which is what a render probe of a few branches cannot.

⚠ **Two rules, because a scan of send calls alone finds the MESSAGES and misses the
KEYBOARD.** They are built in different places. Localizing 42 TikTok messages left
all five buttons English; the same thing happened to the habit card in #1242. One
rule would have passed both times.

The baseline is EMPTY and there is no mechanism to add to it. A module that renders
English to the operator is a defect, not a category — the per-module guards
(`test_{habit,todo,reply,tiktok}_*_are_localized.py`) additionally check that every
key exists in all three locales and that the Russian is not just the English text,
which is a different question from the one asked here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from navig import telegram as telegram_pkg
from navig.gateway.channels import telegram_extensions

TELEGRAM_DIR = Path(telegram_pkg.__file__).parent

#: Calls whose string arguments the operator reads. The channel methods, plus the
#: shapes the card modules actually send through: the raw ``_api_call("sendMessage",
#: …)`` and the module-local ``_edit`` / ``_send_prompt`` helpers (habit, todo, body,
#: extension, agenda), which take the text positionally. ``edit_message`` already
#: matches ``edit_message_text`` (the match is a substring).
SEND = (
    "send_message", "answer_callback", "edit_message", "send_photo", "send_video",
    "send_document", "send_rich_message", "reply_text", "send_media_group",
    "send_audio", "send_voice",
    "_api_call", "_edit", "_send_prompt",
)

#: A literal is language when it carries a Latin letter — one word is enough:
#: "Pinned.", "Saved" and "Retry" are as English as a sentence. A symbol-only
#: string is NOT language — `✕`, `⋯`, `←` mean the same in every locale, and
#: `todo_actions` has exactly those two; that is what the letter test separates
#: (measured on buttons, not assumed: 2 findings became 0).
LETTER = re.compile(r"[A-Za-z]")

_MARKUP = re.compile(r"</?[A-Za-z][^>]*>")
_WORD_START = re.compile(r"[A-Z][a-z]")


def is_language(value: str) -> bool:
    """Whether a literal reads as language an operator would see.

    Markup fragments (`<b>`, `</i>`), symbols and emoji carry no language. A single
    token is language only when it is a capitalised word ("Pinned.", "Undo"): a locale
    key (`tg.msg.x`), a protocol constant (`sendAudio`, `typing`, `HTML`, `ok`) or a
    mime type is an identifier by SHAPE, so the one-word rule never flags those.
    """
    text = _MARKUP.sub("", value)
    if not LETTER.search(text):
        return False
    tokens = text.split()
    letters = [t for t in tokens if LETTER.search(t)]
    if len(letters) > 1:
        return True
    return bool(_WORD_START.match(re.sub(r"^[^A-Za-z]+", "", letters[0])))

#: Translator helpers: their FIRST positional argument is a locale key, not prose.
TRANSLATORS = frozenset({"_t", "t"})

#: Keyword arguments whose string value is a protocol constant, never text.
PROTOCOL_KWARGS = frozenset({"parse_mode"})

#: Dict keys whose string value is a protocol constant, never text — the same set the
#: keyword rule covers, because a send builds its ``parse_mode`` in a dict as often as
#: it passes one.
PROTOCOL_KEYS = frozenset({"callback_data", "parse_mode"})

#: Literals that reach a send call and are verified NOT to be language.
ALLOWED = frozenset({
    "\n\n",
    " — /todo",  # appointments' plain fallback names the command a user types
    "NAVIG Deck",  # the product's name on the chat menu button
    "NAVIG AI",  # the product name as the performer tag of a voice note
    "<code>navig backup show</code>",  # a command, substituted into a localized line
    "[dry-run] continuation would run here.",  # a developer trace, dry-run only
    "\n\n<a href=\"",  # tiktok caption builder: markup around a translated label
    "</a>",             # …and its closing tag
})


def scope() -> list[Path]:
    """Every Telegram card module, discovered from disk.

    Plus every ``gateway/channels/telegram*.py`` — the channel's own command,
    keyboard, voice and error surfaces. They were exempt until 2026-12-14, behind
    a tripwire that failed once they were localized; they now are, so the
    exemption is gone rather than kept as a place to hide things.
    """
    files = sorted(p for p in TELEGRAM_DIR.glob("*.py") if p.name != "__init__.py")
    # The gateway channel itself — /help, the model and provider menus, the voice
    # and photo errors. Its 14 modules held 561 English literals the day this
    # widened (2026-12-14): the directory rule above never reached them, so the
    # surfaces the operator sees most were the ones no guard read.
    files += sorted(Path(telegram_extensions.__file__).parent.glob("telegram*.py"))
    return files


def _docstrings(tree: ast.Module) -> set[str]:
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                out.add(doc)
    return out


def _segments(node: ast.AST) -> list[ast.Constant]:
    """The literal text a composed value contributes: a constant, an f-string's own
    segments, both sides of a ``+`` and both arms of a conditional.

    It does NOT descend into calls or ``{…}`` fields: ``_t("key")`` and
    ``_t("key") or "Tasks"`` are the locale lookup and its fallback, not text the
    module wrote for the operator.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node]
    if isinstance(node, ast.JoinedStr):
        return [v for v in node.values if isinstance(v, ast.Constant)]
    if isinstance(node, ast.BinOp):
        return _segments(node.left) + _segments(node.right)
    if isinstance(node, ast.IfExp):
        return _segments(node.body) + _segments(node.orelse)
    return []


def _local_assignments(tree: ast.Module) -> tuple[dict[int, ast.AST], dict[tuple[int, str], list]]:
    """(innermost enclosing function of every node, values assigned to each local name).

    A card is often composed before the send — ``card = "…"; send_message(c, card)`` —
    and a walk of the send call alone sees only the name.
    """
    owner: dict[int, ast.AST] = {}
    assigned: dict[tuple[int, str], list] = {}
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(func):
            owner[id(node)] = func  # an inner function walks later and wins
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault((id(func), target.id), []).append(value)
    return owner, assigned


def _non_language(call: ast.Call) -> set[int]:
    """ids of literals inside *call* that are identifiers by POSITION, not by value.

    A one-word rule would otherwise flag every locale key, parse mode, dict key,
    callback id and comparison operand. Each is excluded by where it sits, never by
    what it says, so an English word in a text position is still caught. Measured on
    the scoped modules: the 97 one-word literals reaching a send call were all one of
    these shapes, and 0 were left once they were excluded.
    """
    skip: set[int] = set()
    for sub in ast.walk(call):
        if isinstance(sub, ast.Call):
            fname = sub.func.attr if isinstance(sub.func, ast.Attribute) else (
                sub.func.id if isinstance(sub.func, ast.Name) else "")
            if (fname in TRANSLATORS or fname == "get") and sub.args:
                # A locale key / a mapping lookup key — and every literal INSIDE it,
                # so `_t("a" if c else "b")` skips both arms of the ternary, not only
                # the expression node a walk never yields.
                for n in ast.walk(sub.args[0]):
                    skip.add(id(n))
                if fname in TRANSLATORS and len(sub.args) > 1:
                    # `_t(key, "fallback")`: the fallback only backs a keyed lookup
                    for n in ast.walk(sub.args[1]):
                        skip.add(id(n))
            if fname == "_api_call":
                # The raw transport: its positional slots are (token, METHOD, payload)
                # or (METHOD, payload) — every literal among them is protocol
                # (`sendMessage`, `editMessageText`), never operator text.
                skip.update(id(a) for a in sub.args if isinstance(a, ast.Constant))
            if fname == "_send_prompt" and len(sub.args) > 4 and isinstance(sub.args[4], ast.Constant):
                # Position 4 is `kind` — the prompt's state key (`"weigh"`, `"note"`).
                # Position 3 is the operator's `text` and stays judged.
                skip.add(id(sub.args[4]))
            for kw in sub.keywords:
                if kw.arg in PROTOCOL_KWARGS:
                    skip.add(id(kw.value))
        elif isinstance(sub, ast.Dict):
            for key, value in zip(sub.keys, sub.values):
                if key is not None:
                    skip.add(id(key))
                if isinstance(key, ast.Constant) and key.value in PROTOCOL_KEYS:
                    skip.add(id(value))
        elif isinstance(sub, ast.Compare):
            skip.update(id(n) for n in [sub.left, *sub.comparators])
        elif isinstance(sub, ast.Subscript):
            skip.add(id(sub.slice))
    return skip


def _scan(path: Path) -> tuple[list[str], list[str], int, int]:
    """(message offenders, button offenders, send calls seen, buttons seen)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docs = _docstrings(tree)
    owner, assigned = _local_assignments(tree)
    messages: list[str] = []
    buttons: list[str] = []
    sends = seen_buttons = 0

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else (
                node.func.id if isinstance(node.func, ast.Name) else "")
            if any(s in name for s in SEND):
                sends += 1
                skip = _non_language(node)
                literals = [
                    sub for sub in ast.walk(node)
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                ]
                func = owner.get(id(node))
                # Not for `_api_call`: its positional Names are token / method / payload
                # protocol slots, and `method = "pinChatMessage" if … else …` composed
                # through them would flag the API method name as operator text.
                if func is not None and name != "_api_call":
                    for arg in [*node.args, *(k.value for k in node.keywords)]:
                        if isinstance(arg, ast.Name):
                            for value in assigned.get((id(func), arg.id), []):
                                literals += _segments(value)
                for sub in literals:
                    value = sub.value
                    if value in docs or value in ALLOWED or id(sub) in skip:
                        continue
                    if is_language(value):
                        messages.append(f"{path.name}:{sub.lineno}: {value[:70]!r}")

        if isinstance(node, ast.Dict):
            for key, value_node in zip(node.keys, node.values):
                if not (isinstance(key, ast.Constant) and key.value == "text"):
                    continue
                seen_buttons += 1
                for sub in _segments(value_node):
                    if sub.value not in ALLOWED and is_language(sub.value):
                        buttons.append(f"{path.name}:{sub.lineno}: {sub.value[:70]!r}")

        # The card framework's own button type. A third shape, missed by both rules
        # above: the goal card's "▶ Run now" / "✓ Mark done" and the framework's
        # "Close" / "Back" reached a Russian operator in English through it.
        if isinstance(node, ast.Call) and _callee(node) == "CardButton":
            label = node.args[0] if node.args else next(
                (k.value for k in node.keywords if k.arg == "text"), None)
            if label is not None:
                seen_buttons += 1
                for sub in _segments(label):
                    if sub.value not in ALLOWED and is_language(sub.value):
                        buttons.append(f"{path.name}:{sub.lineno}: {sub.value[:70]!r}")

    return messages, buttons, sends, seen_buttons


def _callee(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")


@pytest.fixture(scope="module")
def scanned() -> dict[str, object]:
    messages: list[str] = []
    buttons: list[str] = []
    sends = seen_buttons = live = 0
    for path in scope():
        m, b, s, k = _scan(path)
        messages += m
        buttons += b
        sends += s
        seen_buttons += k
        if s or k:
            live += 1
    return {
        "messages": messages, "buttons": buttons,
        "sends": sends, "seen_buttons": seen_buttons, "live": live,
    }


def test_no_english_message_reaches_the_operator(scanned) -> None:
    offenders = scanned["messages"]
    assert not offenders, (
        "these strings are SENT to the operator as English literals — route them "
        "through the module's locale resolver:\n  " + "\n  ".join(offenders)
    )


def test_no_english_button_reaches_the_operator(scanned) -> None:
    """The half a send-call scan cannot see."""
    offenders = scanned["buttons"]
    assert not offenders, (
        "these BUTTON labels are English literals — route them through the module's "
        "locale resolver:\n  " + "\n  ".join(offenders)
    )


def test_the_scan_actually_read_the_modules(scanned) -> None:
    """Anti-vacuity, counting a PRESENCE rather than an absence.

    Both assertions above pass trivially over an empty walk, and a renamed send
    helper, a moved keyboard or a discovery that returns nothing all produce exactly
    that. Floors are set below the measured values (11 live modules, 84 send calls,
    47 buttons) with room for ordinary churn, not at them.
    """
    files = scope()
    assert len(files) >= 20, f"discovery found {len(files)} modules — is the path right?"
    assert scanned["live"] >= 8, f"only {scanned['live']} modules send or build buttons"
    assert scanned["sends"] >= 50, f"only {scanned['sends']} send calls seen"
    assert scanned["seen_buttons"] >= 30, f"only {scanned['seen_buttons']} buttons seen"


def test_the_rules_would_catch_what_they_are_written_for(tmp_path: Path) -> None:
    """Teeth, on a fixture rather than by mutating a real module.

    Asserts BOTH rules fire and — the part that matters — that the symbol-only
    button and the emoji-only one do NOT, which is the distinction that took the
    button rule from 2 false findings to 0.
    """
    sample = tmp_path / "sample_actions.py"
    sample.write_text(
        "async def go(channel, chat_id):\n"
        "    await channel.send_message(chat_id, 'Could not read that video.')\n"
        "    await _edit(channel, 1, 2, 'Could not save that.', None)\n"
        "    text = 'Hello there'\n"
        "    await channel.send_message(chat_id, text)\n"
        "    await channel.send_media_group(chat_id, [], caption=f'{n} slides via NAVIG')\n"
        "    await channel.send_message(chat_id, 'Pinned.', parse_mode='HTML')\n"
        "    await channel.send_message(chat_id, _t('reply.saved'), parse_mode='HTML')\n"
        "    kb = [\n"
        "        {'text': 'Download', 'callback_data': 'x'},\n"
        "        {'text': '✕', 'callback_data': 'y'},\n"
        "        {'text': '\U0001F3A7', 'callback_data': 'z'},\n"
        "        {'text': f'{MARK_OFF} Switch off', 'callback_data': 'w'},\n"
        "        {'text': f\"\U0001F4CB {_t('pim.rv.tasks') or 'Tasks'}\", 'callback_data': 'v'},\n"
        "    ]\n"
        "    return kb\n",
        encoding="utf-8",
    )
    messages, buttons, sends, seen = _scan(sample)
    # The two sentences, the traced variable, the album caption and the one-word "Pinned."
    # -- but not the locale key or the parse mode.
    assert len(messages) == 5, f"the message rule missed or over-matched: {messages}"
    assert any("Could not save" in m for m in messages), "a module-local _edit was not read"
    assert any("Hello there" in m for m in messages), "a variable passed to a send was not traced"
    assert any("slides via NAVIG" in m for m in messages), "an album caption escaped"
    assert any("Pinned." in m for m in messages), f"a one-word message slipped: {messages}"
    assert len(buttons) == 2, f"expected only the two worded buttons, got: {buttons}"
    assert "Download" in buttons[0] and "Switch off" in buttons[1]
    assert sends == 6 and seen == 5, "the fixture did not exercise every shape"


def test_the_card_button_rule_has_teeth(tmp_path: Path) -> None:
    """``CardButton("…")`` is read too — positional or ``text=`` — while a locale
    lookup and a symbol-only label are not findings."""
    sample = tmp_path / "sample_card.py"
    sample.write_text(
        "def rows():\n"
        "    return (\n"
        "        CardButton('▶ Run now', action='run'),\n"
        "        CardButton(text='Close', action='close'),\n"
        "        CardButton(_t('goal.button.pause'), action='pause'),\n"
        "        CardButton('✕', action='x'),\n"
        "    )\n",
        encoding="utf-8",
    )
    _messages, buttons, _sends, seen = _scan(sample)
    assert seen == 4, f"not every CardButton was read: {seen}"
    assert len(buttons) == 2 and "Run now" in buttons[0] and "Close" in buttons[1], buttons


# --- The product term: Russian and French say "пространство" / "espace" -------------
#
# The term was translated almost everywhere; the natural-language intent card still
# said "Space", so a Russian or French reader met one English word in a translated
# card. Command names, placeholders and <code> spans stay literal and are not checked.

_LITERAL = re.compile(r"<code>.*?</code>|<pre>.*?</pre>|\{[^}]*\}|/\w+|--\w+", re.S)
_ENGLISH_SPACE = re.compile(r"\bSpaces?\b")


def _locale_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _locale_strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _locale_strings(item)


@pytest.mark.parametrize("lang", ["ru", "fr"])
def test_translated_prose_never_says_space_in_english(lang: str) -> None:
    import json  # noqa: PLC0415

    path = TELEGRAM_DIR.parent / "locales" / f"{lang}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data) > 500, "locale file looks truncated"
    offenders = [
        key
        for key, value in data.items()
        for text in _locale_strings(value)
        if _ENGLISH_SPACE.search(_LITERAL.sub("", text))
    ]
    assert offenders == []
    expected = {"ru": "Пространство", "fr": "Espace"}[lang]
    assert data["nl.card.space"] == expected
