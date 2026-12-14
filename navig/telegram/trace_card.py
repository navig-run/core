"""`/trace` as a card: what the session is doing, in sheets instead of a dump.

The old trace printed one long HTML blob: a divider, a paragraph of fields, then a
column of `- label -> value` lines whose arrows and glyphs had been mangled into
plain hyphens.  It was also unreachable by button — "Refresh" *deleted* the message
and sent a new one, so a trace left open in a chat multiplied.

The card keeps the same facts and gives each one a home: a sheet for the state,
bullets for the recent turns and for daemon warnings, a preformatted block for the
latency bars (they are drawn with block characters and need a monospace face), and
buttons that redraw the message they are on.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence

from navig.telegram.card_doc import (
    Bullets,
    Button,
    Card,
    Code,
    Para,
    PullQuote,
    Raw,
    Table,
    esc,
)

#: How much of the message budget the latency bars may assume is already spent.
#: Generating them needs a number before the card exists; this is a budget, not a
#: measurement, so the bars can never be the reason the trace fails to send.
LATENCY_BUDGET = 1200

ROLE_MARK = {"user": "→ you", "human": "→ you", "assistant": "← navig", "system": "· sys"}


def _tr(key: str, default: str, **fields: object) -> str:
    """The operator's-language string for *key*; *default* (English) when the catalog lacks it."""
    try:
        from navig.core.i18n import t

        text = t(key, **fields)
        if text and text != key:
            return text
    except Exception:  # noqa: BLE001 - a missing catalog must not cost the card
        pass
    try:
        return default.format(**fields)
    except (KeyError, IndexError, ValueError):
        return default


def _row(label: str, value: str | Raw) -> list[str | Raw]:
    return [label, value if isinstance(value, Raw) else esc(value)]


def state_rows(
    *,
    bridge_online: bool,
    bridge_url: str,
    messages: int,
    sessions: int,
    tier: str,
    host: str,
    voice: str,
    vault: str,
) -> list[list[str | Raw]]:
    """The four facts a trace is really asked for, as sheet rows."""
    bridge = (
        Raw(_tr("tg.trace.bridge_online", "<b>online</b> <code>{url}</code>", url=esc(bridge_url)))
        if bridge_online
        else Raw(_tr("tg.trace.bridge_offline", "<b>offline</b> — the model router answers"))
    )
    counts = Raw(
        _tr(
            "tg.trace.counts",
            "<b>{messages}</b> msgs · {sessions} session(s)",
            messages=messages,
            sessions=sessions,
        )
    )
    session = Raw(
        _tr(
            "tg.trace.session_line",
            "tier <code>{tier}</code> · host <code>{host}</code> · voice <code>{voice}</code>",
            tier=esc(tier),
            host=esc(host),
            voice=esc(voice),
        )
    )
    return [
        _row(_tr("tg.trace.row_bridge", "🔌 Bridge Grid"), bridge),
        _row(_tr("tg.trace.row_memory", "🧠 Memory"), counts),
        _row(_tr("tg.trace.row_session", "🎚 Session"), session),
        _row(_tr("tg.trace.row_vault", "🔐 Vault"), vault),
    ]


def recent_bullets(recent: Sequence[dict]) -> list[Raw]:
    """One bullet per turn: time, who, and a short preview."""
    bullets: list[Raw] = []
    for message in recent:
        role = str(message.get("role") or "?")
        preview = str(message.get("preview") or "").strip() or _tr("tg.trace.empty", "(empty)")
        stamp = str(message.get("time") or "").strip()
        mark = (
            _tr(f"tg.trace.role_{role}", ROLE_MARK[role]) if role in ROLE_MARK else f"· {esc(role)}"
        )
        head = f"<code>{esc(stamp)}</code> " if stamp else ""
        bullets.append(Raw(f"{head}{mark}: {esc(preview)}"))
    return bullets


def verdict(*, bridge_online: bool, warnings: int, messages: int) -> tuple[str, bool]:
    """One sentence, and whether it deserves a callout."""
    if warnings:
        return (
            _tr(
                "tg.trace.verdict_warn",
                "{n} line(s) in the daemon log want a look — newest last.",
                n=warnings,
            ),
            True,
        )
    if not bridge_online:
        return (
            _tr("tg.trace.verdict_nobridge", "No local bridge on this host — routing is answering directly."),
            False,
        )
    if not messages:
        return (
            _tr("tg.trace.verdict_nomsg", "This session has no messages yet — say something and trace it."),
            False,
        )
    return (_tr("tg.trace.verdict_ok", "Everything answers: bridge, memory, vault."), False)


def trace_card(
    *,
    bridge_online: bool,
    bridge_url: str = "",
    messages: int = 0,
    sessions: int = 0,
    tier: str = "auto",
    host: str = "?",
    voice: str = "?",
    vault: str = "",
    tiers: Sequence[tuple[str, str]] = (),
    recent: Sequence[dict] = (),
    warnings: Sequence[str] = (),
    latency: Sequence[str] = (),
    now: datetime | None = None,
) -> Card:
    """The whole trace as one card."""
    moment = now or datetime.now(timezone.utc)
    card = Card(
        _tr("tg.trace.title", "Recent trace"),
        glyph="🔬",
        meta=moment.strftime("%a %d %b · %H:%M UTC"),
        big=True,
    )

    card.add(
        Table(
            rows=state_rows(
                bridge_online=bridge_online,
                bridge_url=bridge_url,
                messages=messages,
                sessions=sessions,
                tier=tier,
                host=host,
                voice=voice,
                vault=vault,
            ),
            bordered=False,
        )
    )

    if tiers:
        card.add(
            Table(
                rows=[[f"· {label}", Raw(f"<code>{esc(route)}</code>")] for label, route in tiers],
                caption=_tr("tg.trace.tiers", "Tiers"),
                bordered=False,
            )
        )

    sentence, urgent = verdict(
        bridge_online=bridge_online, warnings=len(warnings), messages=messages
    )
    card.add(PullQuote(sentence) if urgent else Para(sentence, style="italic"))

    if recent:
        card.add(Bullets(recent_bullets(recent)))
    else:
        card.add(Para(_tr("tg.trace.no_activity", "No recent activity to show."), style="italic"))

    if warnings:
        card.add(
            Para(
                _tr(
                    "tg.trace.daemon_log",
                    "<b>Daemon log</b> — {n} line(s)",
                    n=len(warnings),
                ),
                style="bold",
            )
        )
        card.add(Bullets([Raw(f"<code>{esc(line[:100])}</code>") for line in warnings[:5]]))

    if latency:
        # Block characters need a monospace face; a table would shear the bars.
        card.add(Code("\n".join(latency), language="text"))

    card.buttons(
        Button(_tr("tg.trace.btn_refresh", "🔄 Refresh"), data="trace_refresh", style="primary"),
        Button(_tr("tg.trace.btn_providers", "🧩 Providers"), data="trace_providers"),
        Button(_tr("tg.trace.btn_model", "🎛 Model"), data="trace_model"),
    )
    card.buttons(Button(_tr("tg.trace.btn_close", "✕ Close"), data="trace_close", style="danger"))
    return card


__all__ = [
    "LATENCY_BUDGET",
    "ROLE_MARK",
    "recent_bullets",
    "state_rows",
    "trace_card",
    "verdict",
]
