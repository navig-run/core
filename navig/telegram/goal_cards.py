"""The standing-goal card: one cycle's report, laid out, with the goal's controls.

A goal's cycle report (``navig.missions.standing_goals``) used to reach Telegram as
one block of text, cut mid-word at 1 500 characters, with nothing to press. It is now
a card::

    🎯 Master mission — financial independence, health, freedom
    cycle 3/200 · continuing · next Sun 6 Dec 18:00

    Needs you
    • one short question per line, three at most

    [ ▶ Run now ] [ ⏸ Pause ]
    [ 💬 Answer ] [ ✓ Mark done ]      (Answer: only while it asks you something)
    [ Full report ] [ Close ]

The card is a status, not the report. When the goal needs the operator it shows only
the questions; otherwise the first few findings. Everything else, with the receipt
and the CLI command, is under **Full report** (and in NAVIG OS → Goals).

The first message goes out through the notification router (so routing, quiet hours
and the deck feed are unchanged); every press is a ``cd:goal:<action>:<goal id>``
callback handled here, which edits that message in place. A press always shows the
goal as it is NOW — an old card's "Full report" opens the latest report, not the one
that card was sent for (each cycle's own text stays on its receipt).

The actions call the same functions the ``navig goal`` CLI calls; nothing is
implemented twice.

Every word the card itself adds — the meta line, notes, buttons, footer, dates and
the report's fixed headings — is in the operator's language (``user.language``, set
with ``/lang``). The report body is the model's; the cycle prompt asks for it in the
same language.

A goal that waits on the operator offers **Answer**: the next message becomes the
goal's input and a cycle runs with it. Before it, "waiting on you" had no exit but
Resume, and a resumed goal asked the same question again and paused again.

A press is acknowledged with a toast at once, and a cycle started from the card
writes its outcome back onto that card when it ends: the note a press leaves sits at
the TOP of a long card, above what the operator is looking at, so without both a
press that worked looked like a press that did nothing.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from navig.telegram.cards import (
    DETAIL,
    SUMMARY,
    Action,
    CardButton,
    Context,
    Screen,
    await_text_reply,
    register_card_action,
    render,
    result_screen,
)

logger = logging.getLogger(__name__)

#: Card prefix (``cd:goal:…``). Unique across the tree; see ``notice_cards``.
PREFIX = "goal"
GLYPH = "🎯"

#: What the summary card carries. The rest is one press away under "Full report".
SUMMARY_CHARS = 600
SECTION_ITEMS = 3
ITEM_CHARS = 200
#: Questions on the summary card, and the longest one. Past three it is a report again.
ASK_ITEMS = 3
ASK_CHARS = 140

#: Canonical report headings (the cycle prompt asks for these, in English, because
#: code reads them) → their locale key. The card shows them translated.
_HEADING_KEYS = {
    "needs you": "goal.heading.needs_you",
    "built": "goal.heading.built",
    "found": "goal.heading.found",
    "changed": "goal.heading.changed",
    "checked": "goal.heading.checked",
    "your answer": "goal.heading.answer",
}

#: The toast each press shows at once (see ``cards.register_card_action``).
_ACK_KEYS = {
    "run": "goal.toast.run",
    "pause": "goal.toast.pause",
    "resume": "goal.toast.resume",
    "done": "goal.toast.done",
    "answer": "goal.toast.answer",
}

#: A section the operator must act on is shown first: it is the only part of a
#: read-only goal's report that changes anything.
_NEEDS_YOU = re.compile(
    r"needs? (?:you|the operator|your)|you need|your (?:move|turn)|waiting (?:on|for) you"
    r"|action(?:s)? (?:needed|required|for you)|\bto[- ]do\b|\bblock(?:ed|ers?)\b|operator action"
    # The same heading when a model translated it despite the prompt (ru, fr).
    r"|нужно от тебя|от тебя нужно|требуется от тебя|pour vous|vous devez",
    re.IGNORECASE,
)
#: A "Needs you" section that only says there is nothing to do.
_NOTHING = re.compile(
    r"^\W*(?:nothing|none|n/?a|no action|not? (?:needed|required)|ничего|нет|rien|aucune?)\b",
    re.IGNORECASE,
)

_BULLET = re.compile(r"^\s*(?:[-*•◦‣·]|\d{1,2}[.)])\s+(.*)$")
_HASH_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_HEADING = re.compile(r"^\s*(?:\*\*|__)(.{1,60}?)(?:\*\*|__)\s*:?\s*$")
_COLON_HEADING = re.compile(r"^\s*([A-Z][^:.!?]{0,58}):\s*$")
_LABEL_LINE = re.compile(r"^\s*(?:\*\*|__)?([A-Z][A-Za-z /&'-]{1,23})(?:\*\*|__)?:(?:\*\*|__)?\s+(\S.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
#: "Cycle 3 report" — the card's own meta line already says which cycle this is.
_CYCLE_TITLE = re.compile(r"^[\s#*_]*cycle\s+\d+\s+report[\s:*_]*$", re.IGNORECASE)


# ── the operator's language ─────────────────────────────────────────────────


def _t(key: str, **fields: Any) -> str:
    """One localized string. A missing key or a broken locale never fails a card."""
    try:
        from navig.core import i18n

        return i18n.t(key, **fields)
    except Exception:  # noqa: BLE001
        logger.debug("goal card string %s unavailable", key, exc_info=True)
        return key


def _pool(key: str) -> list[str]:
    try:
        from navig.core import i18n

        return list(i18n.shared().pool(key))
    except Exception:  # noqa: BLE001
        return []


def state_label(state: str) -> str:
    """``paused`` → ``на паузе`` (in the operator's language)."""
    key = f"goal.state.{state}"
    text = _t(key)
    return state if text == key else text


def why_text(why: str) -> str:
    """A state reason from ``standing_goals`` in the operator's language.

    The engine keeps its reasons as English constants (they are also logged and
    printed by the CLI); the card translates the ones it knows and leaves the rest.
    """
    from navig.missions import standing_goals as sg

    why = str(why or "")
    if why == sg.BLOCKED_WHY:
        return _t("goal.why.blocked")
    if why == sg.BLOCKED_ONCE_WHY:
        return _t("goal.why.blocked_once")
    if why == sg.REMINDER_WHY:
        return _t("goal.why.reminder")
    if why == "the objective is met":
        return _t("goal.why.met")
    if why == "continuing":
        return state_label("active")
    if m := re.fullmatch(r"(\d+) cycles in a row failed", why):
        return _t("goal.why.fail_streak", n=m.group(1))
    if m := re.fullmatch(r"reached its (\d+)-cycle limit", why):
        return _t("goal.why.limit", n=m.group(1))
    if m := re.fullmatch(r"this cycle failed \((\d+) of (\d+) in a row\); retrying next cycle", why):
        return _t("goal.why.retrying", n=m.group(1), limit=m.group(2))
    return why


def _heading(title: str) -> str:
    key = _HEADING_KEYS.get(title.strip().lower())
    return _t(key) if key else title


@dataclass
class Section:
    """One headed part of a report: paragraphs and bullet items, in order."""

    title: str = ""
    lines: list[tuple[str, str]] = field(default_factory=list)  # ("p" | "li", text)

    def size(self) -> int:
        return len(self.title) + sum(len(text) + 2 for _, text in self.lines)


# ── reading a report ────────────────────────────────────────────────────────


def _clean(text: str) -> str:
    return text.strip().strip(":").strip("*_ ").strip()


def parse_report(report: str) -> list[Section]:
    """A free-form report as headed sections.

    The cycle prompt asks for ``**Needs you** / **Found** / **Changed** / **Checked**``,
    but a model writes what it writes, so this reads shapes rather than names: a
    ``#`` or bold or ``Trailing colon:`` line opens a section, ``Label: value`` on one
    line is a section with one paragraph, bullets are bullets, and anything before
    the first heading is an untitled lead. A report with no structure at all comes
    back as one untitled section of paragraphs — still a valid card.
    """
    sections: list[Section] = [Section()]
    for raw in str(report or "").splitlines():
        line = raw.rstrip()
        if not line.strip() or _RULE.match(line) or _CYCLE_TITLE.match(line):
            continue
        bullet = _BULLET.match(line)
        if bullet:
            sections[-1].lines.append(("li", bullet.group(1).strip()))
            continue
        heading = _HASH_HEADING.match(line) or _BOLD_HEADING.match(line) or _COLON_HEADING.match(line)
        if heading:
            sections.append(Section(title=_clean(heading.group(1))))
            continue
        label = _LABEL_LINE.match(line)
        if label:
            sections.append(Section(title=_clean(label.group(1)), lines=[("p", label.group(2).strip())]))
            continue
        sections[-1].lines.append(("p", line.strip()))
    return [s for s in sections if s.title or s.lines]


def _ordered(sections: list[Section]) -> list[Section]:
    """Lead first, then anything the operator must do, then the rest as written."""
    lead = [s for s in sections if not s.title]
    needs = [s for s in sections if s.title and _NEEDS_YOU.search(s.title)]
    rest = [s for s in sections if s.title and not _NEEDS_YOU.search(s.title)]
    return lead + needs + rest


def needs_operator(report: str) -> bool:
    """True when *report* lists something only the operator can do.

    Such a card is kept in the chat until it is dealt with; a report that asks for
    nothing is tidied the next day with the other digests.
    """
    for section in parse_report(report):
        if section.title and _NEEDS_YOU.search(section.title):
            if any(not _NOTHING.match(text) for _, text in section.lines):
                return True
    return False


def _when(iso: str | None) -> str:
    """``2026-12-06T18:00:00`` → ``Sun 6 Dec 18:00`` / ``вс 6 дек 18:00`` (local time).

    Day and month names come from the locale, not ``strftime``: ``%a``/``%b`` follow
    the PROCESS locale, which on the brain is English whatever the operator speaks.
    """
    from datetime import datetime

    try:
        at = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    days, months = _pool("goal.weekdays"), _pool("goal.months")
    day = days[at.weekday()] if len(days) == 7 else f"{at:%a}"
    month = months[at.month - 1] if len(months) == 12 else f"{at:%b}"
    return f"{day} {at.day} {month} {at:%H:%M}"


def _inline(text: str) -> Any:
    """One line as trusted markup: escaped, then bold and code put back."""
    from navig.telegram.card_doc import Raw, esc

    out = esc(text)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out)
    out = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", out)
    return Raw(out)


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    cut = head.rfind(" ")
    return (head[:cut] if cut > limit // 2 else head).rstrip() + "…"


_LEADING_BOLD = re.compile(r"^(?:\*\*|__)(.+?)(?:\*\*|__)")
_FIRST_SENTENCE = re.compile(r"^(.+?[.!?])(?=\s|$)")


def _headline(text: str) -> str:
    """The question itself: an item's bold lead, else its first sentence."""
    text = text.strip()
    match = _LEADING_BOLD.match(text) or _FIRST_SENTENCE.match(text)
    return _shorten((match.group(1) if match else text).strip().rstrip(":"), ASK_CHARS)


def _asks(sections: list[Section]) -> list[str]:
    """What the report asks of the operator, one full text per item."""
    return [
        text
        for section in sections
        if section.title and _NEEDS_YOU.search(section.title)
        for _, text in section.lines
        if not _NOTHING.match(text)
    ]


_DONE_HEADINGS = ("built", "changed")


def _done(sections: list[Section]) -> list[Section]:
    """What the cycle did, as short lines: the news on the card of a goal that works alone."""
    lines = [
        ("li", _headline(text))
        for section in sections
        if section.title.strip().lower() in _DONE_HEADINGS
        for _, text in section.lines
        if not _NOTHING.match(text)
    ]
    return [Section(title="Built", lines=lines[:SECTION_ITEMS])] if lines else []


def _ask_section(asks: list[str]) -> Section:
    return Section(title="Needs you", lines=[("li", text) for text in asks])


def _nodes(sections: list[Section], *, budget: int | None) -> tuple[list[Any], int]:
    """Card nodes for *sections*. With a *budget* (characters) it stops when full and
    returns how many lines were left out; ``None`` renders everything."""
    from navig.telegram.card_doc import Bullets, Heading, Para

    nodes: list[Any] = []
    used = 0
    hidden = 0
    full = False
    for section in sections:
        if full:
            hidden += len(section.lines) or 1
            continue
        if section.title:
            nodes.append(Heading(_heading(section.title)))
            used += len(section.title)
        run: list[Any] = []
        shown = 0
        for index, (kind, text) in enumerate(section.lines):
            if budget is not None:
                text = _shorten(text, ITEM_CHARS)
                over_items = kind == "li" and shown >= SECTION_ITEMS
                if over_items or used + len(text) > budget:
                    hidden += len(section.lines) - index
                    full = full or not over_items
                    break
            used += len(text) + 2
            if kind == "li":
                run.append(_inline(text))
                shown += 1
            else:
                if run:
                    nodes.append(Bullets(run))
                    run = []
                nodes.append(Para(_inline(text)))
        if run:
            nodes.append(Bullets(run))
    return nodes, hidden


def _plain(sections: list[Section], *, budget: int | None) -> str:
    """The same content with no markup — the body a card edit falls back to."""
    out: list[str] = []
    used = 0
    for section in sections:
        if budget is not None and used >= budget:
            break
        block: list[str] = [_heading(section.title)] if section.title else []
        shown = 0
        for kind, text in section.lines:
            if budget is not None:
                text = _shorten(text, ITEM_CHARS)
                if (kind == "li" and shown >= SECTION_ITEMS) or used + len(text) > budget:
                    break
            used += len(text) + 2
            shown += kind == "li"
            block.append(f"• {text}" if kind == "li" else text)
        if block:
            out.append("\n".join(block).replace("**", ""))
    return "\n\n".join(out)


# ── the card ────────────────────────────────────────────────────────────────


def _meta(goal: dict[str, Any], *, cycle: int, state: str, next_run: str | None = None) -> str:
    parts = [_t("goal.meta.cycle", n=cycle, max=goal.get("max_cycles")), state_label(state)]
    if state == "active":
        when = _when(next_run)
        if when:
            parts.append(_t("goal.meta.next", when=when))
        elif goal.get("every"):
            parts.append(_t("goal.meta.schedule", every=goal["every"]))
    elif state == "paused" and _when(next_run):
        # Waiting on the operator with its schedule kept: say when it speaks next.
        parts.append(_t("goal.meta.reminds", when=_when(next_run)))
    return " · ".join(parts)


def _grant_label(held: str) -> str:
    from navig.missions.standing_goals import GRANT_LABELS

    key = f"goal.grant.{held}"
    text = _t(key)
    return GRANT_LABELS.get(held, held) if text == key else text


def _footer(goal: dict[str, Any], receipt_id: str | None) -> str:
    from navig.missions.standing_goals import grant_of

    parts = [_grant_label(grant_of(goal))]
    if receipt_id:
        parts.append(_t("goal.footer.receipt", id=str(receipt_id)[:8]))
    parts.append(f"navig goal show {goal.get('id')}")
    where = _where_it_built(goal)
    if where:
        # A card that says "Built: index.html" and not where it is sends the operator looking.
        link = _view_link(goal)
        parts.append(
            _t("goal.footer.view", link=link)
            if link
            else _t("goal.footer.files", where=where, id=goal.get("id"))
        )
    return " · ".join(parts)


def _summary_footer(goal: dict[str, Any]) -> str:
    """Only where a build goal's result is; the receipt and grant are on the full report."""
    where = _where_it_built(goal)
    if not where:
        return ""
    link = _view_link(goal)
    if link:
        return _t("goal.footer.view", link=link)
    return _t("goal.footer.files", where=where, id=goal.get("id"))


def _view_link(goal: dict[str, Any]) -> str:
    """A signed link to the goal's page, when it has a page and links are on."""
    try:
        from navig.missions import goal_workspace

        return goal_workspace.share_url(str(goal.get("id")))
    except Exception:  # noqa: BLE001 — without a link the card names the folder
        return ""


def _where_it_built(goal: dict[str, Any]) -> str:
    """The folder a build goal's files are in, once it has one. ``""`` otherwise."""
    try:
        from navig.missions import goal_workspace

        folder = goal_workspace.goal_dir(str(goal.get("id")))
        return str(folder) if folder.is_dir() else ""
    except Exception:  # noqa: BLE001 — the pointer is a courtesy; the card still sends
        return ""


def _button(name: str, action: str) -> CardButton:
    return CardButton(_t(f"goal.button.{name}"), action=action)


Rows = tuple[tuple[CardButton, ...], ...]


def _rows(goal: dict[str, Any], state: str, *, report: str = "") -> Rows:
    """The goal's own buttons for *state*. The framework adds Full report and Close.

    **Answer** appears while the report lists something only the operator can do —
    the state a BLOCKED cycle leaves. A goal the operator paused by hand is asking
    nothing, and keeps the plain Resume row.
    """
    from navig.missions.standing_goals import can_resume

    done = _button("done", "done")
    asks = needs_operator(report)
    if state == "active":
        last = (_button("answer", "answer"), done) if asks else (done,)
        return ((_button("run", "run"), _button("pause", "pause")), last)
    resumable = can_resume({**goal, "run_state": state})
    if state == "paused":
        if not resumable:
            return ((done,),)
        if asks:
            return ((_button("answer", "answer"), _button("resume", "resume")), (done,))
        return ((_button("resume", "resume"), done),)
    if state == "stopped" and resumable:
        # Stopped by failed cycles, with cycles left: one press starts it again.
        return ((_button("resume", "resume"),),)
    return ()


def _build(
    goal: dict[str, Any],
    *,
    cycle: int,
    state: str,
    report: str,
    receipt_id: str | None,
    note: str = "",
    failure: str = "",
    full: bool = False,
    answering: bool = False,
    next_run: str | None = None,
    rows: Rows | None = None,
) -> tuple[Any, Screen]:
    """The ``card_doc.Card`` (first send) and its ``Screen`` twin (in-place edits).

    *answering* shows every question in full: the operator is about to reply to them.

    *rows* replaces the state's buttons (the Answer prompt shows only Cancel).
    """
    from navig.telegram.card_doc import Card, Para

    title = str(goal.get("title") or _t("tg.goal_cards.default_title"))
    meta = _meta(goal, cycle=cycle, state=state, next_run=next_run)
    from navig.missions.standing_goals import strip_lead_in

    # A report stored before lead-ins were cut still opens with one.
    sections = _ordered(parse_report(strip_lead_in(report)))
    budget = None if full else SUMMARY_CHARS
    unasked = 0
    if not full:
        asks = _asks(sections)
        if asks and answering:
            sections, budget = [_ask_section(asks)], None
        elif asks:
            unasked = max(0, len(asks) - ASK_ITEMS)
            # A goal that carries on by itself leads with what it did, not with its questions.
            did = _done(sections) if state == "active" else []
            sections = [*did, _ask_section([_headline(text) for text in asks[:ASK_ITEMS]])]
        elif any(s.title for s in sections):
            # "Enough data for the report. Writing." is not news.
            sections = [s for s in sections if s.title]

    footer = _footer(goal, receipt_id) if full else _summary_footer(goal)
    card = Card(title=title, glyph=GLYPH, meta=meta, footer=footer)
    lead: list[str] = []
    if note:
        card.add(Para(note, style="bold"))
        lead.append(note)
    if failure:
        text = _t("goal.failed", error=failure)
        card.add(Para(text))
        lead.append(text)
        if sections:
            card.add(Para(_t("goal.last_good"), style="italic"))
            lead.append(_t("goal.last_good"))
    nodes, hidden = _nodes(sections, budget=budget)
    card.add(*nodes)
    plain = _plain(sections, budget=budget)
    if not sections and not failure:
        card.add(Para(_t("goal.no_report"), style="italic"))
        plain = _t("goal.no_report")
    if hidden or unasked:
        more = _t("goal.more_lines", n=hidden) if hidden else _t("goal.more_asks", n=unasked)
        card.add(Para(more, style="italic"))
        plain = f"{plain}\n\n{more}".strip()

    body = "\n\n".join(part for part in [meta, *lead, plain, footer] if part)
    # The rich twin of the body: the card's own blocks, without its title (the
    # Screen draws the title as its heading).
    rich = Card(meta=card.meta, blocks=card.blocks, footer=card.footer).rich_html()
    if rows is None:
        rows = () if full else _rows(goal, state, report=report)
    screen = Screen(
        title=f"{GLYPH} {title}",
        body=body,
        kind=DETAIL if full else SUMMARY,
        rows=rows,
        open_label=_t("goal.button.full"),
        open_action="full",
        rich_body=rich,
    )
    return card, screen


def digest(
    goal: dict[str, Any],
    *,
    cycle: int,
    state: str,
    why: str,
    report: str,
    receipt_id: str | None,
    succeeded: bool = True,
    next_run: str | None = None,
) -> tuple[Any, list[list[dict[str, str]]]]:
    """``(card, inline_keyboard)`` for one finished cycle — what the router sends."""
    from navig.missions import standing_goals as sg

    if state == "active":
        note = _t("goal.note.optional") if sg.works_alone(goal) and needs_operator(report) else ""
    elif why == sg.REMINDER_WHY:
        note = _t("goal.note.reminder")
    elif why == sg.BLOCKED_WHY:
        note = _t("goal.note.blocked")
    else:
        note = _t("goal.note.state_is", state=state_label(state), why=why_text(why))
    if succeeded:
        shown, failure = report, ""
    else:
        # The goal row keeps the last good report; a failed cycle shows it under the error.
        shown, failure = str(goal.get("last_report") or ""), report
        if state == "active":
            local = why_text(why)
            note = f"{local[:1].upper()}{local[1:]}."
    card, screen = _build(
        goal, cycle=cycle, state=state, report=shown, receipt_id=receipt_id, note=note,
        failure=failure, next_run=next_run,
    )
    _, keyboard = render(screen, Context(PREFIX, str(goal.get("id"))))
    return card, keyboard


def digest_title(goal: dict[str, Any], *, cycle: int, state: str) -> str:
    """The notification title (deck feed, plain transports) in the operator's language."""
    label = state_label("waiting" if state == "paused" else state)
    return _t(
        "goal.digest.title",
        title=goal.get("title"), cycle=cycle, max=goal.get("max_cycles"), state=label,
    )


def _next_run(goal: dict[str, Any]) -> str | None:
    from navig.missions.standing_goals import next_run_of

    return next_run_of(str(goal.get("id")))


def _screen_now(
    goal: dict[str, Any],
    *,
    note: str = "",
    full: bool = False,
    answering: bool = False,
    rows: Rows | None = None,
) -> Screen:
    """The card for *goal* as it stands in the store right now."""
    state = str(goal.get("run_state") or "")
    _, screen = _build(
        goal,
        cycle=int(goal.get("cycles_run") or 0),
        state=state,
        next_run=goal.get("next_run") or (_next_run(goal) if state in ("active", "paused") and not full else None),
        report=str(goal.get("last_report") or ""),
        receipt_id=goal.get("last_receipt_id"),
        note=note,
        failure=str(goal.get("last_error") or ""),
        full=full,
        answering=answering,
        rows=rows,
    )
    return screen


# ── presses ─────────────────────────────────────────────────────────────────


def _store() -> Any:
    from navig.store.board import get_board_store

    return get_board_store()


def _finished_note(goal_id: str, outcome: str | None) -> tuple[dict[str, Any] | None, str]:
    """``(goal now, note)`` for the card a cycle was started from, once it ended."""
    goal = _store().get_goal(goal_id)
    if outcome is None:
        return goal, _t("goal.note.no_daemon")
    if outcome.startswith(("the daemon could not run it", "the daemon returned no result")):
        return goal, _t("goal.note.run_failed", why=outcome)
    if goal is None:
        return None, ""
    state = str(goal.get("run_state") or "")
    waiting = state == "paused" and needs_operator(str(goal.get("last_report") or ""))
    label = state_label("waiting" if waiting else state)
    return goal, _t("goal.note.finished", cycle=int(goal.get("cycles_run") or 0), state=label)


async def _run_now(goal: dict[str, Any], action: Action | None = None) -> None:
    """One cycle, started from the card. Its report arrives as its own new card, and
    the card it was started from says how it ended."""
    import asyncio

    from navig.missions import standing_goals as sg

    outcome = await asyncio.to_thread(sg.run_via_daemon, goal)
    if outcome is None:
        logger.warning("goal %s: Run now found no running daemon to run the cycle", goal.get("id"))
    else:
        logger.info("goal %s: Run now → %s", goal.get("id"), outcome)
    if action is None or action.chat_id is None or action.message_id is None:
        return
    try:
        fresh, note = _finished_note(str(goal["id"]), outcome)
        if fresh is None:
            return
        from navig.telegram.cards import update_card

        await update_card(
            action.chat_id, action.message_id, _screen_now(fresh, note=note),
            Context(PREFIX, str(goal["id"])), channel=action.channel,
        )
    except Exception:  # noqa: BLE001 — the cycle's own card already carries the outcome
        logger.warning("goal %s: could not update the card the cycle was started from", goal.get("id"), exc_info=True)


def _start_cycle(goal: dict[str, Any], action: Action) -> None:
    from navig.core.background import spawn

    spawn(_run_now(goal, action), name=f"goal-run-{goal['id']}")


def _ack(action_name: str) -> str:
    key = _ACK_KEYS.get(action_name)
    return _t(key) if key else ""


async def handle(action: Action) -> Screen | None:
    """One ``cd:goal:<action>:<goal id>`` press (or Answer reply) → the screen to redraw."""
    from navig.missions import standing_goals as sg

    store = _store()
    goal = store.get_goal(action.key)
    if goal is None or not goal.get("objective"):
        return result_screen(_t("goal.gone.title"), _t("goal.gone.body"))

    name = action.action
    if name == "full":
        return _screen_now(goal, full=True)
    if name == "back":
        return _screen_now(goal)
    if name == "pause":
        changed, why = sg.pause_goal(goal["id"], store=store)
        return _screen_now(
            changed or goal,
            note=_t("goal.note.paused") if changed else _t("goal.note.not_paused", why=why),
        )
    if name == "resume":
        changed, why = sg.resume_goal(goal["id"], store=store)
        if not changed:
            return _screen_now(goal, note=_t("goal.note.not_resumed", why=why))
        when = _when(changed.get("next_run"))
        return _screen_now(
            changed, note=_t("goal.note.resumed_at", when=when) if when else _t("goal.note.resumed"),
        )
    if name == "done":
        changed, why = sg.finish_goal(goal["id"], store=store)
        return _screen_now(
            changed or goal,
            note=_t("goal.note.done") if changed else _t("goal.note.not_changed", why=why),
        )
    if name == "run":
        if goal.get("run_state") != "active":
            return _screen_now(goal, note=_t("goal.note.not_started", state=state_label(str(goal.get("run_state")))))
        if sg.cycle_running(goal):
            return _screen_now(goal, note=_t("goal.note.already_running"))
        _start_cycle(goal, action)
        return _screen_now(goal, note=_t("goal.note.started"))
    if name == "answer":
        if action.chat_id is None:
            return None
        # The next plain message in this chat becomes the "reply" action below; any
        # other press, a slash command or 15 minutes drop the prompt.
        await_text_reply(action, "reply")
        return _screen_now(
            goal, note=_t("goal.note.answer_prompt"), answering=True, rows=((_button("cancel", "back"),),),
        )
    if name == "reply":
        if not action.text:
            return _screen_now(goal)
        changed, why = sg.answer_goal(goal["id"], action.text, store=store)
        if changed is None:
            return _screen_now(goal, note=_t("goal.note.answer_refused", why=why))
        if changed.get("run_state") == "active" and not sg.cycle_running(changed):
            _start_cycle(changed, action)
            return _screen_now(changed, note=_t("goal.note.answer_taken"))
        return _screen_now(changed, note=_t("goal.note.answer_saved"))
    return None


def register() -> None:
    """Register the ``goal`` prefix. Idempotent — re-registering replaces the handler."""
    register_card_action(PREFIX, handle, ack=_ack)


# Register on import: the handler must exist in the process that receives the press
# (the gateway), which imports this module next to ``notice_cards``.
register()


__all__ = [
    "PREFIX",
    "Section",
    "digest",
    "digest_title",
    "handle",
    "needs_operator",
    "parse_report",
    "register",
    "state_label",
    "why_text",
]
