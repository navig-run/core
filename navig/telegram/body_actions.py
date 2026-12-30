"""Telegram body check-in — the weigh-in prompt and the weekly card.

The sibling of :mod:`navig.telegram.habit_actions`, and shaped like it, because
the same thing is true of both: a check-in only survives if it costs seconds.

**Where it differs, and why.** A habit is a tap — done or not done. A weight is a
number you read off a scale, and no arrangement of buttons can express 87.4. So
the weigh-in borrows the *journal* pattern instead: ``force_reply`` plus a
disk-backed record of which question is outstanding, so a reply can be
identified as an answer rather than guessed at. Everything in the weekly card
that CAN be a tap (mood, sleep, "all fine") is one.

Cards are SENT by ``navig body checkin --send`` (the CLI, which knows the space)
and answered here, inside the gateway. See ``body_metrics.remember_target`` for
how the two processes agree on which metrics.csv an answer belongs to.

All strings resolve through the operator's ONE global language preference
(``user.language``, changed from the chat with ``/lang``) — this module has no
language switch of its own.

Callback data (Telegram caps it at 64 bytes):
    bm:m:<1-10>:<yyyymmdd>    mood for the week
    bm:sl:<hours>:<yyyymmdd>  typical night's sleep
    bm:tx:ok:<yyyymmdd>       treatment: nothing to report
    bm:tx:no:<yyyymmdd>       treatment: ask for a note
    bm:ed:<yyyymmdd>          reopen a finished card to change an answer

Never diagnoses, never prescribes, never suggests a dose. What the operator
writes about the treatment is recorded verbatim and not interpreted.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from navig.spaces import body_metrics as bm

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "bm:"

#: Extension id gating every surface in this module.
EXTENSION_ID = "health"

_LOCALES_ROOT = Path(__file__).parent / "body_locales"

#: Mood faces, reused from the habit card so one scale looks like one scale.
_MOOD_FACES = [(2, "😞"), (4, "🙁"), (6, "😐"), (8, "🙂"), (10, "😄")]

#: Sleep taps. Round numbers on purpose — the point is a usable estimate in one
#: tap, not a precision nobody has at 19:00 on a Sunday.
_SLEEP_HOURS = [5, 6, 7, 8, 9]

_MONTHS_KEY = "%d.%m"


# ── language ──────────────────────────────────────────────────────────────────

_store: Any = None


def _lang() -> str:
    """The ISO code for the operator's global output language, or "en".

    ``user.language`` holds a NAME ("Russian") because a human wrote it;
    ``language_code`` is the one bridge to the code a lookup needs. Read through
    ``ConfigManager`` — ``_load_global_config()`` returns a validated view that
    DROPS the whole ``user`` subtree, so this would silently always be English.
    """
    try:
        from navig.core.language import language_code, resolve_language  # noqa: PLC0415

        return language_code(resolve_language()) or "en"
    except Exception:  # noqa: BLE001 — a language we cannot resolve is English
        return "en"


def t(key: str, **fields: object) -> str:
    """A localized string, falling back to English and then to the key itself."""
    global _store
    if _store is None:
        from navig.agent.conv.localization import LocalizationStore  # noqa: PLC0415

        _store = LocalizationStore(locales_root=_LOCALES_ROOT)
    text = _store.get(key, _lang())
    if not fields:
        return text
    try:
        return text.format(**fields)
    except (KeyError, IndexError, ValueError):
        # A locale file with a broken placeholder must not take the check-in down.
        logger.debug("locale placeholder mismatch for %r", key)
        return text


# ── extension gate ────────────────────────────────────────────────────────────


def extension_is_off() -> bool:
    """True when the Health extension is switched off. Never raises."""
    try:
        from navig.gateway.channels.telegram_extensions import is_enabled  # noqa: PLC0415

        return not is_enabled(EXTENSION_ID)
    except Exception:  # noqa: BLE001
        return False


def extension_banner() -> str:
    """The warning shown above any surface reporting check-in state.

    Suppressing delivery leaves the schedule intact, so the cron job still reads
    ``enabled: true`` while nothing arrives. Returns "" when the extension is on,
    so a caller can prepend it unconditionally.
    """
    return t("ext.off") + "\n" if extension_is_off() else ""


# ── callback data packing ─────────────────────────────────────────────────────


def _compact(day: str) -> str:
    """2026-09-05 -> 20260905 (callback data is byte-budgeted)."""
    return day.replace("-", "")


def _expand(compact: str) -> str:
    return f"{compact[0:4]}-{compact[4:6]}-{compact[6:8]}"


def _short_date(day: str) -> str:
    try:
        return date.fromisoformat(day).strftime(_MONTHS_KEY)
    except ValueError:
        return day


# ── the daily weigh-in ────────────────────────────────────────────────────────


def build_weigh_prompt(path: Path, day: str) -> tuple[str, dict[str, Any]]:
    """``(text, reply_markup)`` for the morning weigh-in.

    ``force_reply``, and deliberately NO inline keyboard: Telegram will not carry
    both on one message, and the overwhelmingly common action here is typing a
    number. force_reply opens the reply box pre-addressed to this message, which
    makes typing 87.4 a single interaction — and makes the answer *identifiable*,
    so a bare number sent at any other moment is never swallowed into the record.

    Skip and same-as-last therefore become typed words rather than buttons. That
    is the right trade: they are the rare cases, and a button that cost the
    common case its one-tap path would be a bad bargain.
    """
    last = bm.latest(path)
    lines = [extension_banner() + f"<b>{html.escape(t('weigh.title'))}</b>", ""]
    if last:
        lines.append(
            f"<i>{html.escape(t('weigh.last', value=f'{last[1]:g}', date=_short_date(last[0].isoformat())))}</i>"
        )
    else:
        lines.append(f"<i>{html.escape(t('weigh.first'))}</i>")
    lines += [
        "",
        f"<i>{html.escape(t('weigh.hint'))}</i>",
        f"<i>{html.escape(t('weigh.options'))}</i>",
    ]
    return "\n".join(lines), {"force_reply": True, "selective": True}


# ── the weekly card ───────────────────────────────────────────────────────────


def _trend_line(summary: dict) -> str:
    avg, trend = summary.get("average"), summary.get("trend")
    if avg is None:
        return f"<i>{html.escape(t('week.nodata'))}</i>"
    kg = t("unit.kg")
    if trend is None:
        change = t("week.no_prior")
    else:
        change = f"{trend:+.1f} {kg}"
    spark = summary.get("sparkline") or ""
    logged = t("week.logged", n=summary.get("recorded"), total=summary.get("days"))
    return (
        f"{html.escape(t('week.average'))}: <b>{avg:.1f} {html.escape(kg)}</b>  "
        f"({html.escape(change)})\n"
        f"<code>{html.escape(spark)}</code>  <i>{html.escape(logged)}</i>"
    )


#: Prefix on the button that holds the current answer. A tick rather than a
#: colour: Telegram inline buttons have no selected state of their own, so the
#: label is the only place a choice can be shown.
_PICKED = "✓ "

#: The note prefix a treatment answer is stored under, inside the day's notes.
_TX = "treatment:"


def _treatment_of(notes: str) -> str | None:
    """The LATEST treatment answer in a day's notes: ``"ok"``, ``"note"`` or None.

    Notes accumulate with ``"; "``, so a day can hold both a typed note and a
    later "all fine" tap. The last one is what the operator meant most recently.
    """
    latest = None
    for part in (notes or "").split(";"):
        part = part.strip()
        if part.lower().startswith(_TX):
            latest = "ok" if part[len(_TX):].strip().lower() == "ok" else "note"
    return latest


def weekly_answers(path: Path, day: str, chat_id: int | None = None) -> dict[str, str | None]:
    """What has been answered on this week's card, read back from the record.

    ``treatment`` is ``"pending"`` while a note has been asked for and not yet
    typed, so the card can show that the question is in hand rather than open.
    """
    try:
        _, rows = bm.read_metrics(path)
    except bm.MetricsReadError:
        rows = []
    row = next((r for r in rows if r.get("date") == day), {})
    treatment = _treatment_of(row.get("notes") or "")
    # A note asked for today supersedes an earlier answer: reopening a card that held
    # "all fine" and choosing "something to report" must not fold it straight back.
    if chat_id is not None:
        pending = bm.pending_prompt(chat_id)
        if pending and pending[0] == "note" and pending[1] == day:
            treatment = "pending"
    return {
        "mood": (row.get("mood_1_10") or "").strip() or None,
        "sleep": (row.get("sleep_hours") or "").strip() or None,
        "treatment": treatment,
    }


def weekly_complete(answers: dict[str, str | None]) -> bool:
    """All three questions answered. A note still being typed is not an answer."""
    return bool(
        answers.get("mood")
        and answers.get("sleep")
        and answers.get("treatment") in ("ok", "note")
    )


def _mood_face(value: str | None) -> str | None:
    for v, face in _MOOD_FACES:
        if str(v) == str(value):
            return face
    return value


def _sleep_label(value: str | None) -> str | None:
    if not value:
        return None
    try:
        number = float(value)
        shown = f"{number:g}"
    except ValueError:
        shown = value
    return f"{shown}{t('unit.h')}"


def _treatment_label(value: str | None) -> str | None:
    return {
        "ok": t("week.tx_ok"),
        "note": t("week.tx_note"),
        "pending": t("week.tx_pending"),
    }.get(value or "")


def weekly_summary(answers: dict[str, str | None]) -> str:
    """One line naming every answer — the completion receipt's body."""
    return t(
        "week.done_summary",
        mood=_mood_face(answers.get("mood")) or "—",
        sleep=_sleep_label(answers.get("sleep")) or "—",
        treatment=_treatment_label(answers.get("treatment")) or "—",
    )


def build_weekly_card(
    path: Path,
    day: str,
    *,
    chat_id: int | None = None,
    expanded: bool = False,
) -> tuple[str, dict[str, Any]]:
    """``(text, reply_markup)`` for the Sunday check-in.

    Leads with the 7-day average rather than the latest reading: day-to-day
    weight is mostly water, and a single pair of readings a week apart cannot
    tell a real change from noise.

    **It shows what has been answered.** Telegram buttons have no selected state,
    so a tap that only answered "Сохранено" left the card looking untouched —
    reported as *"when I click it doesn't mark, it just says saved, so I can't see
    what I selected"*. Each answer is ticked on its button AND written next to its
    question, read back from the record rather than from the tap, so the card
    shows what actually landed.

    **A finished card folds.** Once all three are answered the keyboard collapses
    to a single ✎ button (``expanded=True`` reopens it), so a done check-in stops
    looking like an open one.
    """
    summary = bm.summarize(path, ending=date.fromisoformat(day))
    compact = _compact(day)
    answers = weekly_answers(path, day, chat_id)
    done = weekly_complete(answers)

    title = t("week.done_title") if done else t("week.title")
    lines = [
        extension_banner() + f"<b>{html.escape(title)}</b>",
        "",
        _trend_line(summary),
    ]

    clinician = _clinician_line(summary.get("trend"))
    if clinician:
        lines.append(f"\n⚠️ <i>{html.escape(clinician)}</i>")

    def _question(n: int, key: str, shown: str | None) -> str:
        text = f"{n}. {html.escape(t(key))}"
        return f"{text} — <b>{html.escape(shown)}</b>" if shown else text

    # The three questions, in the same order as the three button rows below —
    # Telegram renders the keyboard under the whole message, so the only thing
    # tying a question to its row is that order.
    lines += [
        "",
        _question(1, "week.mood_q", _mood_face(answers["mood"])),
        _question(2, "week.sleep_q", _sleep_label(answers["sleep"])),
        _question(3, "week.treatment_q", _treatment_label(answers["treatment"])),
        "",
        f"<i>{html.escape(t('week.safety'))}</i>",
    ]

    if done and not expanded:
        keyboard = [[{"text": t("btn.edit"), "callback_data": f"bm:ed:{compact}"}]]
        return "\n".join(lines), {"inline_keyboard": keyboard}

    def _mark(label: str, picked: bool) -> str:
        return f"{_PICKED}{label}" if picked else label

    keyboard = [
        [
            {
                "text": _mark(face, str(value) == str(answers["mood"])),
                "callback_data": f"bm:m:{value}:{compact}",
            }
            for value, face in _MOOD_FACES
        ],
        [
            {
                "text": _mark(f"{h}{t('unit.h')}", _same_number(h, answers["sleep"])),
                "callback_data": f"bm:sl:{h}:{compact}",
            }
            for h in _SLEEP_HOURS
        ],
        [
            {
                "text": _mark(t("btn.fine"), answers["treatment"] == "ok"),
                "callback_data": f"bm:tx:ok:{compact}",
            },
            {
                "text": _mark(t("btn.note"), answers["treatment"] in ("note", "pending")),
                "callback_data": f"bm:tx:no:{compact}",
            },
        ],
    ]

    return "\n".join(lines), {"inline_keyboard": keyboard}


def _same_number(a: object, b: object) -> bool:
    """``7`` and ``"7.0"`` are the same answer; the CSV stores strings."""
    try:
        return b is not None and float(a) == float(b)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


def _clinician_line(trend: float | None) -> str | None:
    """One neutral sentence when the trend is fast. Never an interpretation.

    The threshold comes from body_metrics, not from the CLI module: this runs
    inside the gateway, which must not import a command module — and the two
    surfaces must not be able to disagree about when the line appears.
    """
    if trend is None or trend > -bm.FAST_LOSS_KG_PER_WEEK:
        return None
    return t("clinician", delta=f"{abs(trend):.1f}")


# ── callbacks ─────────────────────────────────────────────────────────────────


async def handle_callback(
    channel: Any,
    cb_data: str,
    chat_id: int,
    message_id: int,
    user_id: int,
) -> str:
    """Apply one tap and return the toast text.

    The write happens before the toast is answered, so what the toast claims is
    what actually landed on disk.
    """
    parts = cb_data.split(":")
    if len(parts) < 3:
        return "?"
    action = parts[1]
    path = bm.resolve_target(chat_id)

    try:
        if action == "ed":
            # Reopen a folded card so one answer can be changed.
            day = _expand(parts[2])
            bm.remember_weekly_card(chat_id, message_id, day)
            await _redraw_card(channel, chat_id, message_id, path, day, expanded=True)
            return ""

        if len(parts) < 4:
            return "?"
        day = _expand(parts[3])
        before = weekly_answers(path, day, chat_id)
        # Every tap names the card it came from, which is the one reliable way a
        # typed treatment note arriving later can find the card to redraw.
        bm.remember_weekly_card(chat_id, message_id, day)

        if action == "m":
            bm.upsert(path, day, {"mood_1_10": parts[2]})
        elif action == "sl":
            bm.upsert(path, day, {"sleep_hours": parts[2]})
        elif action == "tx" and parts[2] == "ok":
            # A second tap on "all fine" used to append a second "treatment: ok".
            if before["treatment"] != "ok":
                _append_note(path, day, "treatment: ok")
        elif action == "tx":
            await ask_for_note(channel, chat_id, day)
            await _redraw_card(channel, chat_id, message_id, path, day)
            return t("week.noted")
        else:
            return "?"

        after = weekly_answers(path, day, chat_id)
        announced = await _announce_if_done(channel, chat_id, day, after)
        # Redraw when an answer changed — or when this tap is the one that
        # completes the week, even if it changed nothing. A card answered before
        # this redraw existed holds all three answers already, so its next tap is
        # a no-op write; without this it would announce "done" while the card
        # stayed open and unmarked. The folded card always differs from the open
        # one, so this cannot be refused as "message is not modified".
        if after != before or announced:
            await _redraw_card(channel, chat_id, message_id, path, day)
        return t("week.saved")
    except bm.MetricsReadError as exc:
        logger.warning("body check-in callback could not write: %s", exc)
        return "⚠️"


async def _redraw_card(
    channel: Any,
    chat_id: int,
    message_id: int,
    path: Path,
    day: str,
    *,
    expanded: bool = False,
) -> bool:
    """Re-render the weekly card in place from the record. True when it landed.

    Never raises — the answer is already on disk, and a card that fails to redraw
    must not turn a saved tap into an error toast.
    """
    text, markup = build_weekly_card(path, day, chat_id=chat_id, expanded=expanded)
    try:
        result = await channel._api_call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": markup,
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("weekly card %s could not be redrawn: %s", message_id, exc)
        return False
    # `_api_call` reports a refused call by returning None. The callers only
    # redraw when an answer CHANGED, so "message is not modified" cannot be the
    # reason — this is a real failure and belongs in the log.
    if result is None:
        logger.warning("weekly card %s in chat %s was not redrawn", message_id, chat_id)
        return False
    return True


async def _announce_if_done(
    channel: Any, chat_id: int, day: str, answers: dict[str, str | None]
) -> str | None:
    """Send the one completion message the first time the card is complete.

    An edit raises no notification and does not move to the bottom of the chat —
    measured on this very feature: a finished card that only redraws looks, from
    the chat list, exactly like one nobody answered. So completion is a NEW
    message, once per week (:func:`body_metrics.claim_weekly_done`).

    Returns the text sent, or None when there was nothing to announce.
    """
    if not weekly_complete(answers) or not bm.claim_weekly_done(chat_id, day):
        return None
    text = f"<b>{html.escape(t('week.done_title'))}</b>\n{html.escape(weekly_summary(answers))}"
    try:
        sent = await channel._api_call(
            "sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("weekly check-in completion could not be sent: %s", exc)
        sent = None
    if sent is None:
        # Not delivered: give the claim back so the next answer announces it.
        bm.unclaim_weekly_done(chat_id, day)
        return None
    return text


async def after_note(channel: Any, chat_id: int, day: str) -> str | None:
    """A typed treatment note just landed: redraw the card, announce if done.

    Returns the completion text when this note finished the week, so the caller
    can send that INSTEAD of its generic "✅ saved" — one receipt per answer. The
    week is claimed here; a caller whose send fails gives it back with
    :func:`body_metrics.unclaim_weekly_done`.
    """
    card = bm.weekly_card(chat_id)
    if card is None or card[1] != day:
        return None
    path = bm.resolve_target(chat_id)
    await _redraw_card(channel, chat_id, card[0], path, day)
    answers = weekly_answers(path, day, chat_id)
    if not weekly_complete(answers) or not bm.claim_weekly_done(chat_id, day):
        return None
    return f"{t('week.done_title')}\n{weekly_summary(answers)}"


def _append_note(path: Path, day: str, text: str) -> None:
    """Add to the day's notes without discarding what is already there."""
    _, rows = bm.read_metrics(path)
    existing = next(
        ((r.get("notes") or "") for r in rows if r.get("date") == day), ""
    )
    merged = f"{existing}; {text}" if existing.strip() else text
    bm.upsert(path, day, {"notes": merged})


# ── the two force_reply prompts ───────────────────────────────────────────────


async def ask_for_weight(channel: Any, chat_id: int, day: str, path: Path) -> None:
    """Send the weigh-in prompt and remember that an answer is owed."""
    text, keyboard = build_weigh_prompt(path, day)
    await _send_prompt(channel, chat_id, day, text, "weigh", keyboard)


async def ask_for_note(channel: Any, chat_id: int, day: str) -> None:
    """Ask for the treatment note, recorded verbatim and never interpreted."""
    await _send_prompt(channel, chat_id, day, t("week.note_prompt"), "note", None)


async def _send_prompt(
    channel: Any,
    chat_id: int,
    day: str,
    text: str,
    kind: str,
    keyboard: dict[str, Any] | None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "reply_markup": keyboard or {"force_reply": True, "selective": True},
    }
    try:
        result = await channel._api_call("sendMessage", payload)
    except Exception as exc:  # noqa: BLE001
        logger.warning("body %s prompt failed (chat=%s): %s", kind, chat_id, exc)
        return
    # `channel._api_call` returns the Message itself (``result["result"]``), not the
    # whole envelope — so reading ``["result"]["message_id"]`` off it always gave
    # None, the prompt was recorded with no id, and the typed answer to an
    # on-demand /weigh could never be matched to it. Accept both shapes.
    from navig.checkins.state import message_id_of  # noqa: PLC0415

    prompt_id = message_id_of(result)
    bm.set_prompt(chat_id, kind, day, prompt_id)


# ── consuming a typed answer ──────────────────────────────────────────────────


_LINK = re.compile(r"https?://\S+", re.IGNORECASE)


def consume_reply(chat_id: int, text: str) -> str | None:
    """Record a typed answer to the outstanding prompt; return the confirmation.

    ``None`` means "this was not an answer" — the caller must then let the
    message continue down the normal handler chain rather than swallowing it.
    The caller is responsible for having already checked that the message is a
    reply to the prompt's message id.
    """
    pending = bm.pending_prompt(chat_id)
    if pending is None:
        return None
    kind, day, _mid = pending
    path = bm.resolve_target(chat_id)
    body = (text or "").strip()

    # The prompt keeps the client's reply box armed, so a link sent for reading arrives as a
    # "reply" to it. A bare link is never a note, and no weight has a link in it.
    if _LINK.fullmatch(body) or (kind == "weigh" and _LINK.search(body)):
        return None

    if kind == "note":
        if body.lower() in {"skip", "cancel", "stop", "no", "-", "пропустить", "нет"}:
            bm.clear_prompt(chat_id)
            return t("weigh.skipped")
        _append_note(path, day, f"treatment: {body}")
        bm.clear_prompt(chat_id)
        return t("week.saved")

    if kind == "weigh":
        if body.lower() in {"skip", "cancel", "stop", "no", "-", "пропустить", "нет"}:
            bm.clear_prompt(chat_id)
            return t("weigh.skipped")
        if body.lower() in {"same", "как вчера", "то же", "idem", "pareil"}:
            last = bm.latest(path)
            if last is None:
                return t("weigh.no_previous")
            bm.upsert(path, day, {"weight_kg": f"{last[1]:g}"})
            bm.clear_prompt(chat_id)
            return t("weigh.recorded", value=f"{last[1]:g}")
        try:
            value = bm.parse_weight(body)
        except bm.WeightParseError:
            # Deliberately does NOT clear the prompt: the question is still open,
            # so the next attempt is still recognised as an answer to it.
            return t("weigh.unreadable")
        last = bm.latest(path)
        if bm.is_implausible_jump(value, last[1] if last else None):
            if not bm.confirm_value(chat_id, value):
                delta = abs(value - last[1]) if last else 0.0
                return t("weigh.implausible", value=f"{value:g}", delta=f"{delta:.1f}")
        bm.upsert(path, day, {"weight_kg": f"{value:g}"})
        bm.clear_prompt(chat_id)
        return t("weigh.recorded", value=f"{value:g}")

    return None


def next_weekly_day(today: date | None = None) -> date:
    """The next Sunday on or after *today* — the weekly card's natural anchor."""
    day = today or date.today()
    return day + timedelta(days=(6 - day.weekday()) % 7)


# ── Settling the prompt in place ──────────────────────────────────────────────


def settled_text(path: Path, day: str, value: float) -> str:
    """What the weigh-in prompt becomes once it has been answered."""
    average = bm.moving_average(path, days=7, ending=date.fromisoformat(day))
    if average is None:
        return t("weigh.settled", value=f"{value:g}")
    return t("weigh.settled_avg", value=f"{value:g}", avg=f"{average:g}")


async def dismiss_prompt(channel: Any, chat_id: int, message_id: int) -> bool:
    """Delete the answered prompt. True when the delete landed.

    **This is the only thing that disarms ``force_reply``.** Editing the message
    rewrites its TEXT; the client's reply box stays pointed at that message id and
    re-arms itself whenever the app restarts, rendering its own cached copy of the
    original question. Measured on the operator's chat 2026-09-27: the weight was
    recorded at 14:10, `editMessageText` was never rejected once in the log — and
    at 14:52 the compose box still read "⚖️ Вес сегодня утром? Прошлый раз: 125 кг,
    26.09", a question they had already answered, quoting a value already
    superseded. From their side the bot had asked again.

    There is no API for clearing a ``force_reply``: ``editMessageReplyMarkup``
    takes an inline keyboard only. Removing the message removes the reply target,
    and with it the box. The ✅ receipt the caller always sends is what remains in
    the chat, so the answer is still visible — the question is not.

    Bots may only delete messages younger than 48 hours, so this can legitimately
    fail on a prompt answered days late; :func:`settle_prompt` is the fallback.
    """
    try:
        result = await channel._api_call(
            "deleteMessage", {"chat_id": chat_id, "message_id": message_id}
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not dismiss the weigh-in prompt: %s", exc)
        return False
    # `_api_call` reports a REJECTED call by returning None rather than raising —
    # the same trap documented in `settle_prompt` below.
    if result is None:
        logger.warning(
            "weigh-in prompt %s in chat %s could not be deleted — falling back to "
            "rewriting it in place",
            message_id,
            chat_id,
        )
        return False
    return True


async def settle_prompt(channel: Any, chat_id: int, message_id: int, text: str) -> bool:
    """Rewrite the answered prompt in place. True when the edit landed.

    The FALLBACK for when the prompt cannot be deleted (see
    :func:`dismiss_prompt`, which is tried first because it is the only thing that
    disarms the reply box). Rewriting at least makes the quoted text an answer
    rather than a question, which is strictly better than leaving it — but the box
    itself stays armed, so this is a mitigation, not the cure.
    """
    try:
        result = await channel._api_call(
            "editMessageText",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "parse_mode": "HTML",
                # Explicit empty markup: omitting it leaves any old buttons live
                # on a message that now says the day is settled.
                "reply_markup": {"inline_keyboard": []},
            },
        )
    except Exception as exc:  # noqa: BLE001
        # A message too old to edit, or deleted. The caller falls back to sending
        # — the operator must never be left without confirmation that it landed.
        logger.warning("could not settle the weigh-in prompt: %s", exc)
        return False

    # ⚠ `_api_call` reports a REJECTED call by returning None, not by raising —
    # `if result.get("ok"): return result.get("result")`, otherwise it falls
    # through. So `return True` after the call treated "message is not modified"
    # / "message can't be edited" as a settled prompt, the caller skipped its
    # `✅ {confirmation}` fallback, and the operator who had just answered the
    # weigh-in got silence. Their weight was recorded; only the receipt was lost,
    # which from the chat is indistinguishable from losing the measurement.
    if result is None:
        # WARNING, not debug: this is the branch that ends with a person
        # believing their data was thrown away, and debug is not captured at the
        # daemon's normal level — so it used to be silent in the log too.
        logger.warning(
            "weigh-in prompt %s in chat %s could not be edited — falling back to a "
            "separate confirmation message",
            message_id,
            chat_id,
        )
        return False
    return True
