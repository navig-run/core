"""The standing-goal card: one cycle's report, laid out, with the goal's controls.

A goal's cycle report (``navig.missions.standing_goals``) used to reach Telegram as
one block of text, cut mid-word at 1 500 characters, with nothing to press. It is now
a card::

    🎯 Master mission — financial independence, health, freedom
    cycle 3/200 · continuing · next Sun 6 Dec 18:00

    Needs you
    • …
    Found
    • …

    [ ▶ Run now ] [ ⏸ Pause ]
    [ ✓ Mark done ]
    [ Full report ] [ Close ]

The first message goes out through the notification router (so routing, quiet hours
and the deck feed are unchanged); every press is a ``cd:goal:<action>:<goal id>``
callback handled here, which edits that message in place. A press always shows the
goal as it is NOW — an old card's "Full report" opens the latest report, not the one
that card was sent for (each cycle's own text stays on its receipt).

The actions call the same functions the ``navig goal`` CLI calls; nothing is
implemented twice.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from navig.telegram.cards import (
    DETAIL,
    SUMMARY,
    CardButton,
    Context,
    Screen,
    register_card_action,
    render,
    result_screen,
)

logger = logging.getLogger(__name__)

#: Card prefix (``cd:goal:…``). Unique across the tree; see ``notice_cards``.
PREFIX = "goal"
GLYPH = "🎯"

#: What the summary card carries. The rest is one press away under "Full report".
SUMMARY_CHARS = 1400
SECTION_ITEMS = 5
ITEM_CHARS = 260

_STATE_LABEL = {"active": "continuing", "done": "done", "stopped": "stopped", "paused": "paused"}

#: A section the operator must act on is shown first: it is the only part of a
#: read-only goal's report that changes anything.
_NEEDS_YOU = re.compile(
    r"needs? (?:you|the operator|your)|you need|your (?:move|turn)|waiting (?:on|for) you"
    r"|action(?:s)? (?:needed|required|for you)|\bto[- ]do\b|\bblock(?:ed|ers?)\b|operator action",
    re.IGNORECASE,
)
#: A "Needs you" section that only says there is nothing to do.
_NOTHING = re.compile(r"^\W*(?:nothing|none|n/?a|no action|not? (?:needed|required))\b", re.IGNORECASE)

_BULLET = re.compile(r"^\s*(?:[-*•◦‣·]|\d{1,2}[.)])\s+(.*)$")
_HASH_HEADING = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_BOLD_HEADING = re.compile(r"^\s*(?:\*\*|__)(.{1,60}?)(?:\*\*|__)\s*:?\s*$")
_COLON_HEADING = re.compile(r"^\s*([A-Z][^:.!?]{0,58}):\s*$")
_LABEL_LINE = re.compile(r"^\s*(?:\*\*|__)?([A-Z][A-Za-z /&'-]{1,23})(?:\*\*|__)?:(?:\*\*|__)?\s+(\S.*)$")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
#: "Cycle 3 report" — the card's own meta line already says which cycle this is.
_CYCLE_TITLE = re.compile(r"^[\s#*_]*cycle\s+\d+\s+report[\s:*_]*$", re.IGNORECASE)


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
    """``2026-12-06T18:00:00`` → ``Sun 6 Dec 18:00`` (the scheduler's local time)."""
    from datetime import datetime

    try:
        at = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return ""
    return f"{at:%a} {at.day} {at:%b} {at:%H:%M}"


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
            nodes.append(Heading(section.title))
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
        block: list[str] = [section.title] if section.title else []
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
    parts = [f"cycle {cycle}/{goal.get('max_cycles')}", _STATE_LABEL.get(state, state)]
    if state == "active":
        when = _when(next_run)
        if when:
            parts.append(f"next {when}")
        elif goal.get("every"):
            parts.append(f"schedule {goal['every']}")
    elif state == "paused" and _when(next_run):
        # Waiting on the operator with its schedule kept: say when it speaks next.
        parts.append(f"reminds you {_when(next_run)}")
    return " · ".join(parts)


def _footer(goal: dict[str, Any], receipt_id: str | None) -> str:
    from navig.missions.standing_goals import GRANT_LABELS, grant_of

    held = grant_of(goal)
    parts = [GRANT_LABELS.get(held, held)]
    if receipt_id:
        parts.append(f"receipt {str(receipt_id)[:8]}")
    parts.append(f"navig goal show {goal.get('id')}")
    where = _where_it_built(goal)
    if where:
        # A card that says "Built: index.html" and not where it is sends the operator looking.
        link = _view_link(goal)
        parts.append(
            f"view it: {link}" if link else f"its files: {where} · open: navig goal open {goal.get('id')}"
        )
    return " · ".join(parts)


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


def _rows(goal: dict[str, Any], state: str) -> tuple[tuple[CardButton, ...], ...]:
    """The goal's own buttons for *state*. The framework adds Full report and Close."""
    from navig.missions.standing_goals import can_resume

    if state == "active":
        return (
            (CardButton("▶ Run now", action="run"), CardButton("⏸ Pause", action="pause")),
            (CardButton("✓ Mark done", action="done"),),
        )
    resumable = can_resume({**goal, "run_state": state})
    if state == "paused":
        row = (CardButton("✓ Mark done", action="done"),)
        return (((CardButton("▶ Resume", action="resume"), *row) if resumable else row),)
    if state == "stopped" and resumable:
        # Stopped by failed cycles, with cycles left: one press starts it again.
        return ((CardButton("▶ Resume", action="resume"),),)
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
    next_run: str | None = None,
) -> tuple[Any, Screen]:
    """The ``card_doc.Card`` (first send) and its ``Screen`` twin (in-place edits)."""
    from navig.telegram.card_doc import Card, Para

    title = str(goal.get("title") or "Standing goal")
    meta = _meta(goal, cycle=cycle, state=state, next_run=next_run)
    sections = _ordered(parse_report(report))
    budget = None if full else SUMMARY_CHARS

    card = Card(title=title, glyph=GLYPH, meta=meta, footer=_footer(goal, receipt_id))
    lead: list[str] = []
    if note:
        card.add(Para(note, style="bold"))
        lead.append(note)
    if failure:
        text = f"✗ The latest cycle did not finish: {failure}"
        card.add(Para(text))
        lead.append(text)
        if sections:
            card.add(Para("Last good report:", style="italic"))
            lead.append("Last good report:")
    nodes, hidden = _nodes(sections, budget=budget)
    card.add(*nodes)
    plain = _plain(sections, budget=budget)
    if not sections and not failure:
        card.add(Para("(no report)", style="italic"))
        plain = "(no report)"
    if hidden:
        more = f"… {hidden} more line{'s' if hidden != 1 else ''} — Full report"
        card.add(Para(more, style="italic"))
        plain = f"{plain}\n\n{more}".strip()

    body = "\n\n".join(part for part in [meta, *lead, plain, _footer(goal, receipt_id)] if part)
    # The rich twin of the body: the card's own blocks, without its title (the
    # Screen draws the title as its heading).
    rich = Card(meta=card.meta, blocks=card.blocks, footer=card.footer).rich_html()
    screen = Screen(
        title=f"{GLYPH} {title}",
        body=body,
        kind=DETAIL if full else SUMMARY,
        rows=() if full else _rows(goal, state),
        open_label="Full report",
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
    note = "" if state == "active" else f"This goal is {state}: {why}."
    if succeeded:
        shown, failure = report, ""
    else:
        # The goal row keeps the last good report; a failed cycle shows it under the error.
        shown, failure = str(goal.get("last_report") or ""), report
        if state == "active":
            note = f"{why[:1].upper()}{why[1:]}."
    card, screen = _build(
        goal, cycle=cycle, state=state, report=shown, receipt_id=receipt_id, note=note,
        failure=failure, next_run=next_run,
    )
    _, keyboard = render(screen, Context(PREFIX, str(goal.get("id"))))
    return card, keyboard


def _next_run(goal: dict[str, Any]) -> str | None:
    from navig.missions.standing_goals import next_run_of

    return next_run_of(str(goal.get("id")))


def _screen_now(goal: dict[str, Any], *, note: str = "", full: bool = False) -> Screen:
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
    )
    return screen


# ── presses ─────────────────────────────────────────────────────────────────


def _store() -> Any:
    from navig.store.board import get_board_store

    return get_board_store()


async def _run_now(goal: dict[str, Any]) -> None:
    """One cycle, started from a button. Its report arrives as its own new card."""
    import asyncio

    from navig.missions import standing_goals as sg

    outcome = await asyncio.to_thread(sg.run_via_daemon, goal)
    if outcome is None:
        logger.warning("goal %s: Run now found no running daemon to run the cycle", goal.get("id"))
    else:
        logger.info("goal %s: Run now → %s", goal.get("id"), outcome)


async def handle(action: Any) -> Screen | None:
    """One ``cd:goal:<action>:<goal id>`` press → the screen to redraw the card with."""
    from navig.missions import standing_goals as sg

    store = _store()
    goal = store.get_goal(action.key)
    if goal is None or not goal.get("objective"):
        return result_screen("This goal no longer exists", "It was removed. List yours: navig goal list")

    name = action.action
    if name == "full":
        return _screen_now(goal, full=True)
    if name == "back":
        return _screen_now(goal)
    if name == "pause":
        changed, why = sg.pause_goal(goal["id"], store=store)
        return _screen_now(changed or goal, note="⏸ Paused — no cycles until you resume it." if changed else f"Not paused: {why}.")
    if name == "resume":
        changed, why = sg.resume_goal(goal["id"], store=store)
        if not changed:
            return _screen_now(goal, note=f"Not resumed: {why}.")
        when = _when(changed.get("next_run"))
        return _screen_now(changed, note=f"▶ Resumed — next cycle {when}." if when else "▶ Resumed.")
    if name == "done":
        changed, why = sg.finish_goal(goal["id"], store=store)
        return _screen_now(changed or goal, note="✓ Marked done — no more cycles." if changed else f"Not changed: {why}.")
    if name == "run":
        if goal.get("run_state") != "active":
            return _screen_now(goal, note=f"Not started: goal is {goal.get('run_state')}.")
        if sg.cycle_running(goal):
            return _screen_now(goal, note="A cycle is already running — its report arrives as a new card.")
        from navig.core.background import spawn

        spawn(_run_now(goal), name=f"goal-run-{goal['id']}")
        return _screen_now(goal, note="▶ Cycle started — its report arrives as a new card in a few minutes.")
    return None


def register() -> None:
    """Register the ``goal`` prefix. Idempotent — re-registering replaces the handler."""
    register_card_action(PREFIX, handle)


# Register on import: the handler must exist in the process that receives the press
# (the gateway), which imports this module next to ``notice_cards``.
register()


__all__ = ["PREFIX", "Section", "digest", "handle", "needs_operator", "parse_report", "register"]
