"""Tap-triage for files arriving in Telegram.

You send the bot a file. It answers with **one card**: what the file looks like,
where it thinks the file belongs (`branding · 94% · a monochrome wordmark`), and
the few buttons that matter. A confident answer needs no tap at all — the card is
already a receipt with a ``↩ undo``. An unsure answer is one tap, and the tap
files the file, writes provenance next to it, and turns the card into a receipt.

Design rules this module exists to keep:

* **The card is the message.** One message per file, edited in place; a triage
  chat that grows two messages per tap is a chat nobody reads.
* **State lives in SQLite, not in the callback payload.** ``callback_data`` is
  ``ib:<row id>:<code>`` — 12 bytes against Telegram's 64-byte limit — so a
  button pressed after a gateway restart still resolves.
* **Nothing is destructive.** Filing copies out of the catalog's media cache;
  undo removes the copy it made and refuses if the file changed. The Telegram
  message and the cache are never touched.
* **The prefix is declared.** ``ib:`` belongs to the ``inbox`` Telegram
  extension, so switching that extension off really does switch the buttons off
  (the repo's callback-prefix guard enforces the declaration).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, replace
from html import escape
from typing import Any

from navig.inbox import triage as core
from navig.inbox.destinations import Destination, get_destination
from navig.inbox.store import InboxStore, TriageItem
from navig.inbox.tag_intent import read_tags

logger = logging.getLogger(__name__)

def _t(key: str, fallback: str) -> str:
    """A button label or note in the operator's language.

    The four labels below are built in three places and the note in a fourth, so
    one resolver keeps them from drifting back into English on a Russian install.
    ``fallback`` is the English literal: a missing locale entry must never leave
    a button blank or a receipt without its line.
    """
    try:
        from navig.core import i18n  # noqa: PLC0415 — a label is not worth an import cycle

        text = i18n.t(key)
        return fallback if text == key else text
    except Exception:  # noqa: BLE001 — a label is never worth an exception
        return fallback

def _tf(key: str, fallback: str, **fields: object) -> str:
    """Like ``_t`` for a line with placeholders; the English fallback is formatted too."""
    text = _t(key, fallback)
    try:
        return text.format(**fields)
    except (KeyError, IndexError, ValueError):
        return fallback.format(**fields)


#: The extension's callback prefix. Keep in sync with TelegramExtension("inbox").
PREFIX = "ib:"

_KIND_ICON = {
    "image": "🖼",
    "video": "🎬",
    "audio": "🎧",
    "document": "📄",
    "code": "🧩",
    "archive": "🗜",
    "other": "📎",
}

#: How many full destinations the "more" picker shows per card (buttons, not rows).
_PICKER_LIMIT = 12


# ── Entry point from the catalog analyzer ────────────────────


async def on_media_ready(channel: Any, media_id: int) -> None:
    """Triage one freshly analysed media item. Never raises into the analyzer."""
    settings = core.settings_from_config()
    if not settings.enabled:
        return
    try:
        from navig.gateway.channels.telegram_extensions import is_enabled  # noqa: PLC0415

        # The extension switch covers the filing, not just its buttons: with it off
        # the callback gate rejects Undo, so nothing may be filed either.
        if not is_enabled("inbox"):
            return
        from navig.store.telegram_catalog import get_telegram_catalog  # noqa: PLC0415

        catalog = get_telegram_catalog()
        media = catalog.get_media(media_id)
        if not media or not media.get("local_path"):
            return
        chat_id = int(media.get("chat_id") or 0)
        if not settings.accepts_chat(chat_id):
            return
        # Re-analysis (the deck's refresh) must not file the same media twice, nor
        # re-file what the operator kept or undid.
        if media.get("id") is not None and InboxStore().triage_for_media(media["id"]):
            return
        # The sender passes the bot's own access gate before anything is classified,
        # written or posted: the catalog records media from senders the gate
        # refuses, and ``chat_ids`` only narrows where triage runs.
        if not _sender_authorized(channel, catalog, media):
            logger.debug("triage skipped media %s: sender not authorised", media_id)
            return
        payload: dict[str, Any] = {}
        if media.get("message_id"):
            payload = catalog.get_message_payload(chat_id, int(media["message_id"]))
        ctx = core.context_from_media(media, payload)
        # Everything below does real work (document extraction, a model call, up
        # to 8s of network, a file copy). The gateway's event loop must never
        # block on a triage, so the whole plan runs off-loop.
        ctx = await asyncio.to_thread(_enrich_document, ctx)
        outcome = await asyncio.to_thread(_plan, ctx, settings)
        if outcome.filed is not None and outcome.filed.ok and outcome.auto_destination is not None:
            await _post_receipt(
                channel,
                outcome.item.id or 0,
                ctx,
                outcome.auto_destination,
                outcome.proposal,
                auto=True,
                path=str(outcome.filed.path or ""),
            )
            return
        await _post_card(
            channel,
            InboxStore(),
            outcome.item,
            ctx,
            outcome.destinations,
            outcome.proposal,
            outcome.verdict,
            outcome.space,
        )
    except Exception:  # noqa: BLE001 — a triage bug must never break the catalog
        logger.warning("triage hand-off failed for media %s", media_id, exc_info=True)


def _sender_authorized(channel: Any, catalog: Any, media: dict[str, Any]) -> bool:
    """The channel's access rule, applied to whoever sent this media (fails closed)."""
    check = getattr(channel, "_is_user_authorized", None)
    if check is None or not media.get("message_id"):
        return False
    chat_id = int(media.get("chat_id") or 0)
    message = catalog.get_message_by_ref(chat_id, int(media["message_id"])) or {}
    # Telegram group and channel ids are negative; a DM's chat id is the user's.
    return bool(check(int(message.get("sender_id") or 0), chat_id, chat_id < 0))


def _enrich_document(ctx: core.SourceContext) -> core.SourceContext:
    """Give a document the text the analyzer deliberately skips for it.

    Images and media get OCR/transcripts from the catalog analyzer; a PDF, docx
    or spreadsheet gets nothing there, so its classification would rest on the
    filename alone. The inbox engine already turns ANY file into text (cached),
    so triage borrows exactly that and nothing more.
    """
    if ctx.media_class != "document" or ctx.ocr or ctx.transcript or ctx.description:
        return ctx
    if not ctx.source_path:
        return ctx
    try:
        from dataclasses import replace  # noqa: PLC0415

        from navig.inbox.extract import extract  # noqa: PLC0415

        result = extract(ctx.source_path)
    except Exception:  # noqa: BLE001 — unreadable document still triages by name
        logger.debug("triage: document extraction failed", exc_info=True)
        return ctx
    text = (result.text or "").strip()
    if not text:
        return ctx
    return replace(ctx, ocr=text[: core.TEXT_CAP])


@dataclass
class _Outcome:
    """Everything one triage decided, ready to render as a receipt or a card."""

    item: TriageItem
    proposal: core.Proposal
    verdict: core.AutoDecision
    destinations: list[Destination]
    space: str
    filed: core.FilingResult | None = None
    auto_destination: Destination | None = None


def _plan(ctx: core.SourceContext, settings: core.TriageSettings) -> _Outcome:
    """Classify, record, and file when the verdict says we may — off the event loop.

    Caption tags are read first: a ``#space`` picks the space, a ``#folder`` picks
    the destination and files with no model call; everything else is the model's
    job inside the default space.
    """
    intent = core.resolve_tag_intent(ctx.caption)
    if intent.space is not None:
        space_name, space_root = intent.space
    else:
        space_name, space_root = core.resolve_space_target(settings.space)
    destinations = core.space_destinations(space_root, space=space_name)
    knobs = core.space_knobs(space_root)
    proposal, verdict = core.decide_with_intent(ctx, settings, destinations, knobs, intent)

    store = InboxStore()
    item = core.record_item(ctx, space=space_name, proposal=proposal, store=store)
    if not verdict.auto:
        return _Outcome(item, proposal, verdict, destinations, space_name)
    destination = get_destination(destinations, proposal.kind)
    if destination is None:
        return _Outcome(item, proposal, verdict, destinations, space_name)
    result = core.file_item(ctx, destination, store=store, item_id=item.id or 0, proposal=proposal)
    if result.ok:
        return _Outcome(item, proposal, verdict, destinations, space_name, result, destination)
    logger.warning("auto-file failed for item %s: %s", item.id, result.error)
    return _Outcome(
        item,
        replace(proposal, reason=f"auto-file failed: {result.error}", method="heuristic"),
        core.AutoDecision(False, f"auto-file failed: {result.error}"),
        destinations,
        space_name,
    )


# ── Cards ────────────────────────────────────────────────────


def card_text(
    ctx: core.SourceContext,
    proposal: core.Proposal,
    destinations: list[Destination],
    verdict: core.AutoDecision,
    *,
    space: str = "",
) -> str:
    """The proposal card — short enough to read on a phone in one glance."""
    icon = _KIND_ICON.get(ctx.media_class, "📎")
    dest = get_destination(destinations, proposal.kind)
    where = dest.relpath if dest else _t("tg.triage.leave", "leave in Telegram")
    lines = [
        f"{icon} <b>{escape(_short(ctx.display_name, 60))}</b> · {_size(ctx.size)}",
        _tf(
            "tg.triage.sure",
            "→ <b>{where}</b>  ·  {pct} sure",
            where=escape(where),
            pct=f"{proposal.confidence:.0%}",
        ),
        f"<i>{escape(_short(proposal.reason, 90))}</i>",
    ]
    if space:
        lines[1] = _tf(
            "tg.triage.sure_in",
            "→ <b>{where}</b> in <b>{space}</b>  ·  {pct} sure",
            where=escape(where),
            space=escape(space),
            pct=f"{proposal.confidence:.0%}",
        )
    if not verdict.auto:
        lines.append(f"<i>{escape(verdict.why)}</i>")
    if ctx.forward_from:
        lines.append(
            _tf(
                "tg.triage.forwarded",
                "<i>forwarded from {who}</i>",
                who=escape(_short(ctx.forward_from, 40)),
            )
        )
    tags = read_tags(ctx.caption)
    if tags:
        lines.append("🏷 " + " ".join(f"#{escape(tag)}" for tag in tags[:6]))
    return "\n".join(lines)


def card_keyboard(
    item_id: int,
    proposal: core.Proposal,
    destinations: list[Destination],
) -> dict[str, Any]:
    """One primary button, two runners-up, and the escape hatches."""
    primary = get_destination(destinations, proposal.kind) or (destinations[0] if destinations else None)
    rows: list[list[dict[str, str]]] = []
    if primary is not None:
        rows.append(
            [
                {
                    "text": f"✅ {_button(primary.kind)}",
                    "callback_data": f"{PREFIX}{item_id}:a",
                }
            ]
        )
    alts: list[Destination] = []
    for kind, _score in proposal.alternatives:
        dest = get_destination(destinations, kind)
        if dest is not None and dest.kind != (primary.kind if primary else "") and len(alts) < 2:
            alts.append(dest)
    for dest in alts:
        # By position among ALL destinations, the code the callback already reads for
        # the picker: it cannot drift when an alternative is filtered out.
        code = f"d{destinations.index(dest)}"
        row = [{"text": _button(dest.kind), "callback_data": f"{PREFIX}{item_id}:{code}"}]
        rows.append(row)
    rows.append(
        [
            {"text": _t("triage.more", "⋯ More"), "callback_data": f"{PREFIX}{item_id}:m"},
            {"text": _t("triage.keep", "📥 Keep"), "callback_data": f"{PREFIX}{item_id}:k"},
        ]
    )
    return {"inline_keyboard": rows}


def picker_keyboard(item_id: int, destinations: list[Destination]) -> dict[str, Any]:
    """Every destination in this space, two per row, plus a way back."""
    rows: list[list[dict[str, str]]] = []
    row: list[dict[str, str]] = []
    for index, dest in enumerate(destinations[:_PICKER_LIMIT]):
        row.append({"text": _button(dest.kind), "callback_data": f"{PREFIX}{item_id}:d{index}"})
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": _t("triage.back", "⬅ Back"), "callback_data": f"{PREFIX}{item_id}:z"}])
    return {"inline_keyboard": rows}


def receipt_text(
    ctx: core.SourceContext,
    destination: Destination | None,
    proposal: core.Proposal | None,
    *,
    path: str = "",
    kept: bool = False,
    auto: bool = False,
) -> str:
    if kept:
        return _tf(
            "tg.triage.kept_receipt",
            "📥 <b>Kept</b> · {name}\n<i>nothing filed</i>",
            name=escape(_short(ctx.display_name, 60)),
        )
    space = getattr(destination, "space", "") if destination is not None else ""
    where = f"{space}/{destination.relpath}" if space and destination else (
        destination.relpath if destination else "?"
    )
    lines = [
        _tf("tg.triage.filed", "✅ <b>Filed</b> → <b>{where}</b>", where=escape(where))
        + (_t("tg.triage.auto", "  ·  auto") if auto else ""),
        f"{escape(_short(ctx.display_name, 50))} → <code>{escape(_short(_basename(path), 60))}</code>",
    ]
    if proposal is not None and proposal.confidence:
        lines.append(f"<i>{proposal.confidence:.0%} · {escape(proposal.method)} · {escape(_short(proposal.reason, 70))}</i>")
    return "\n".join(lines)


async def _post_card(
    channel: Any,
    store: InboxStore,
    item: TriageItem,
    ctx: core.SourceContext,
    destinations: list[Destination],
    proposal: core.Proposal,
    verdict: core.AutoDecision,
    space: str,
) -> None:
    chat_id = ctx.chat_id or item.chat_id
    message_id = await _send(
        channel,
        chat_id,
        card_text(ctx, proposal, destinations, verdict, space=space),
        card_keyboard(item.id or 0, proposal, destinations),
    )
    if message_id and item.id is not None:
        store.update_triage(item.id, card_chat_id=chat_id, card_message_id=message_id)


async def _post_receipt(
    channel: Any,
    item_id: int,
    ctx: core.SourceContext,
    destination: Destination,
    proposal: core.Proposal,
    *,
    auto: bool,
    path: str,
) -> None:
    await _send(
        channel,
        ctx.chat_id,
        receipt_text(ctx, destination, proposal, path=path, auto=auto),
        {"inline_keyboard": [[{"text": _t("triage.undo", "↩ Undo"), "callback_data": f"{PREFIX}{item_id}:u"}]]},
    )


# ── Button presses ───────────────────────────────────────────


async def handle_callback(channel: Any, callback_query: dict[str, Any], cb_data: str) -> None:
    """One press: accept, choose another destination, keep, browse, or undo."""
    cq_id = str(callback_query.get("id") or "")
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")
    parts = cb_data.split(":")
    if len(parts) < 3 or not parts[1].isdigit():
        await _answer(channel, cq_id, _t("tg.triage.btn_expired", "Button expired"))
        return
    item_id = int(parts[1])
    code = parts[2]

    settings = core.settings_from_config()
    if not settings.enabled:
        await _answer(
            channel, cq_id, _t("tg.triage.off", "Inbox triage is switched off."), alert=True
        )
        return

    store = InboxStore()
    item = store.get_triage(item_id)
    if item is None:
        await _answer(channel, cq_id, _t("tg.triage.card_expired", "This card has expired."))
        return

    try:
        destinations, space_root = _destinations_for(item)
        if code == "u":
            await _do_undo(channel, store, item, cq_id, chat_id, message_id)
            return
        if code == "k":
            await _do_keep(channel, store, item, cq_id, chat_id, message_id)
            return
        if code == "m" and message_id is not None:
            await _answer(channel, cq_id, "")
            await _edit_markup(channel, chat_id, message_id, picker_keyboard(item_id, destinations))
            return
        if code == "z" and message_id is not None:
            await _answer(channel, cq_id, "")
            proposal = _proposal_of(item)
            verdict = core.AutoDecision(False, "pick a folder")
            await _edit(
                channel,
                chat_id,
                message_id,
                card_text(_ctx_of(item), proposal, destinations, verdict, space=item.space),
                card_keyboard(item_id, proposal, destinations),
            )
            return
        kind = _kind_for_code(code, item, destinations)
        if kind is None:
            await _answer(
                channel, cq_id, _t("tg.triage.folder_gone", "That folder is no longer available.")
            )
            return
        await _do_file(channel, store, item, kind, destinations, cq_id, chat_id, message_id)
    except core.TriageError as exc:
        await _answer(channel, cq_id, str(exc)[:190], alert=True)
    except Exception:  # noqa: BLE001 — a bug answers the press instead of hanging it
        logger.warning("triage callback %s failed", cb_data, exc_info=True)
        await _answer(
            channel,
            cq_id,
            _t("tg.triage.failed", "That did not work — see the NAVIG log."),
            alert=True,
        )


async def _do_file(
    channel: Any,
    store: InboxStore,
    item: TriageItem,
    kind: str,
    destinations: list[Destination],
    cq_id: str,
    chat_id: Any,
    message_id: Any,
) -> None:
    if item.status not in ("pending", "kept"):
        await _answer(
            channel,
            cq_id,
            _tf("tg.triage.already", "Already {status}.", status=item.status),
            alert=False,
        )
        return
    ctx = _ctx_of(item)
    if kind == core.KEEP:
        await _do_keep(channel, store, item, cq_id, chat_id, message_id)
        return
    dest = get_destination(destinations, kind)
    if dest is None:
        await _answer(
                channel, cq_id, _t("tg.triage.folder_gone", "That folder is no longer available.")
            )
        return
    proposal = core.proposal_for_kind(kind, destinations, method="manual")
    result = await asyncio.to_thread(
        core.file_item, ctx, dest, store=store, item_id=item.id or 0, proposal=proposal
    )
    if not result.ok:
        await _answer(
            channel,
            cq_id,
            _tf("tg.triage.file_failed", "Could not file: {error}", error=result.error)[:190],
            alert=True,
        )
        return
    await _answer(
        channel, cq_id, _tf("tg.triage.filed_to", "Filed to {path}", path=dest.relpath)
    )
    if message_id is not None:
        await _edit(
            channel,
            chat_id,
            message_id,
            receipt_text(ctx, dest, proposal, path=str(result.path or "")),
            {"inline_keyboard": [[{"text": _t("triage.undo", "↩ Undo"), "callback_data": f"{PREFIX}{item.id}:u"}]]},
        )


async def _do_keep(
    channel: Any,
    store: InboxStore,
    item: TriageItem,
    cq_id: str,
    chat_id: Any,
    message_id: Any,
) -> None:
    if item.status == "kept":
        await _answer(channel, cq_id, _t("tg.triage.already_kept", "Already kept."))
        return
    if item.status != "pending":
        await _answer(
            channel, cq_id, _tf("tg.triage.already", "Already {status}.", status=item.status)
        )
        return
    core.keep_item(item.id or 0, store)
    await _answer(channel, cq_id, _t("tg.triage.kept_toast", "Kept in Telegram"))
    if message_id is not None:
        await _edit(
            channel,
            chat_id,
            message_id,
            receipt_text(_ctx_of(item), None, None, kept=True),
            None,
        )


async def _do_undo(
    channel: Any,
    store: InboxStore,
    item: TriageItem,
    cq_id: str,
    chat_id: Any,
    message_id: Any,
) -> None:
    try:
        result = await asyncio.to_thread(core.undo_item, item.id or 0, store)
    except core.TriageError as exc:
        await _answer(channel, cq_id, str(exc)[:190], alert=True)
        return
    await _answer(channel, cq_id, _t("tg.triage.undone_toast", "Undone — the copy is gone."))
    if message_id is not None:
        text = (
            f"{_t('tg.triage.undone_head', '↩ <b>Undone</b>')}\n"
            f"<i>{escape(_short(item.destination or item.kind, 50))} · "
            f"{_t('triage.undone_note', 'copy removed, the Telegram file is untouched')}</i>"
        )
        await _edit(channel, chat_id, message_id, text, None)
    logger.info("triage undo: %s", result)


# ── Small helpers ────────────────────────────────────────────


def _destinations_for(item: TriageItem) -> tuple[list[Destination], Any]:
    space_name, root = core.resolve_space_target(item.space or None)
    return core.space_destinations(root, space=space_name), root


def _kind_for_code(code: str, item: TriageItem, destinations: list[Destination]) -> str | None:
    """Translate a short callback code into a destination kind."""
    if code == "a":
        return item.kind or None
    if code in ("b", "c"):
        index = 0 if code == "b" else 1
        try:
            alternatives = json.loads(item.alternatives or "[]")
        except json.JSONDecodeError:
            alternatives = []
        if index < len(alternatives):
            candidate = alternatives[index][0]
            return candidate if get_destination(destinations, candidate) else None
        return None
    if code.startswith("d") and code[1:].isdigit():
        index = int(code[1:])
        if 0 <= index < len(destinations):
            return destinations[index].kind
    return None


def _ctx_of(item: TriageItem) -> core.SourceContext:
    """Rebuild the evidence from the row — a callback has no payload of its own."""
    meta: dict[str, Any] = {}
    try:
        meta = json.loads(item.meta or "{}")
    except json.JSONDecodeError:
        meta = {}
    text = meta.get("text") if isinstance(meta.get("text"), dict) else {}
    source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
    return core.SourceContext(
        chat_id=int(item.chat_id or 0),
        message_id=item.message_id,
        media_id=item.media_id,
        filename=item.filename,
        kind=str(meta.get("media_kind") or ""),
        mime=str(meta.get("mime") or ""),
        source_path=item.source_path,
        caption=str(text.get("caption") or ""),
        ocr=str(text.get("ocr") or ""),
        transcript=str(text.get("transcript") or ""),
        description=str(text.get("visual_description") or ""),
        sender=str(source.get("sender") or ""),
        forward_from=str(source.get("forwarded_from") or ""),
        size=int(meta.get("size") or 0),
    )


def _proposal_of(item: TriageItem) -> core.Proposal:
    try:
        alternatives = json.loads(item.alternatives or "[]")
    except json.JSONDecodeError:
        alternatives = []
    return core.Proposal(
        kind=item.kind,
        confidence=float(item.confidence or 0.0),
        method=item.method or "heuristic",
        reason=item.reason or "",
        alternatives=tuple((str(a[0]), float(a[1])) for a in alternatives if isinstance(a, list) and a),
    )


def _button(kind: str) -> str:
    clean = kind.replace("-", " ").strip()
    return clean[:24]


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").split("/")[-1] if path else ""


def _size(size: int) -> str:
    if not size:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return ""


async def _send(channel: Any, chat_id: Any, text: str, keyboard: dict[str, Any] | None) -> int | None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if keyboard:
        payload["reply_markup"] = keyboard
    try:
        result = await channel._api_call("sendMessage", payload)
    except Exception:  # noqa: BLE001
        logger.warning("triage: sendMessage failed", exc_info=True)
        return None
    return _message_id(result)


async def _edit(
    channel: Any,
    chat_id: Any,
    message_id: Any,
    text: str,
    keyboard: dict[str, Any] | None,
) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if keyboard:
        payload["reply_markup"] = keyboard
    try:
        await channel._api_call("editMessageText", payload)
        if keyboard is None:
            await _edit_markup(channel, chat_id, message_id, None)
    except Exception:  # noqa: BLE001 — an un-editable card (older than 48h) is not an error
        logger.debug("triage: editMessageText refused", exc_info=True)


async def _edit_markup(
    channel: Any, chat_id: Any, message_id: Any, keyboard: dict[str, Any] | None
) -> None:
    try:
        await channel._api_call(
            "editMessageReplyMarkup",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": keyboard or {"inline_keyboard": []},
            },
        )
    except Exception:  # noqa: BLE001
        logger.debug("triage: editMessageReplyMarkup refused", exc_info=True)


async def _answer(channel: Any, cq_id: str, text: str, *, alert: bool = False) -> None:
    try:
        await channel._api_call(
            "answerCallbackQuery",
            {"callback_query_id": cq_id, "text": text[:190], "show_alert": alert},
        )
    except Exception:  # noqa: BLE001 — an expired query id is not an error worth raising
        logger.debug("triage: answerCallbackQuery failed", exc_info=True)


def _message_id(result: Any) -> int | None:
    if not isinstance(result, dict):
        return None
    if isinstance(result.get("message_id"), int):
        return result["message_id"]
    inner = result.get("result")
    if isinstance(inner, dict) and isinstance(inner.get("message_id"), int):
        return inner["message_id"]
    return None
