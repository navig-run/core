"""Deliver a Markdown document: readable in NAVIG OS and Telegram, opened by nobody.

A report used to reach the operator by launching an editor on their screen — a window
nobody asked for, on one machine, and nothing on the phone. :func:`deliver` gives a
document the same contract as any NAVIG message (:mod:`navig.notify.publish`):

* the Feed row carries the text and the ``.md`` itself, so NAVIG OS shows it formatted
  and opens the file on a click;
* Telegram gets a rich message (``sendRichMessage`` renders the Markdown natively) while the
  type's Telegram switch is on. The ``.md`` follows, silently, only when the message could not
  hold the whole text: a file next to the same words was noise.

On a machine linked to a Brain the document is handed to the Brain: the Feed NAVIG OS
reads lives there. A Brain that cannot take it is an error, never a local copy nobody
would see.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

logger = logging.getLogger("navig.notify.document")

#: The largest document accepted (UTF-8 bytes). A report is text; anything bigger is a file.
MAX_BYTES = 1024 * 1024
#: What the Feed row keeps inline. The attached file always holds the whole text.
FEED_BODY_CHARS = 60_000
#: ``sendRichMessage`` takes 32768 characters; room is left for the "continues" line.
TELEGRAM_CHARS = 32_000
_CLASSIC_CHARS = 3_500
_RETRY_WINDOW_S = 15 * 60

_HEADING = re.compile(r"^#\s+(?P<title>.+?)\s*#*\s*$")
_UNSAFE_NAME = re.compile(r"[^\w.\- ]+")


def documents_dir() -> Path:
    """Where delivered documents are kept. Its own folder, because the Feed serves it."""
    from navig.platform.paths import data_dir

    return data_dir() / "notify" / "documents"


def safe_name(name: str) -> str:
    """A bare ``*.md`` file name: no directories, no surprises."""
    base = re.split(r"[\\/]", str(name or ""))[-1]
    base = _UNSAFE_NAME.sub("-", base).strip(" .-")
    stem = re.sub(r"\.(md|markdown|txt)$", "", base, flags=re.IGNORECASE)[:80].strip(" .-")
    return f"{stem or 'document'}.md"


def split_heading(markdown: str, *, fallback: str = "") -> tuple[str, str]:
    """``(title, body)``: a leading ``# Heading`` is the title and leaves the body."""
    text = markdown.lstrip("\ufeff\r\n")
    first, _, rest = text.partition("\n")
    match = _HEADING.match(first.strip())
    if match:
        return match["title"], rest.strip()
    return fallback, text.strip()


def clip(text: str, limit: int) -> str:
    """*text* cut at a paragraph (else a line) so no Markdown block is left half open."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = head.rfind("\n\n")
    if cut < limit // 2:
        cut = head.rfind("\n")
    if cut < limit // 2:
        cut = limit
    head = head[:cut].rstrip()
    if len(re.findall(r"^\s*```", head, flags=re.MULTILINE)) % 2:
        head += "\n```"
    return head + "\n\n…"


def _check(name: str, markdown: str, type_key: str) -> None:
    from navig.notify.types import TYPE_KEYS

    if type_key not in TYPE_KEYS:
        raise ValueError(f"unknown notification type {type_key!r}")
    if not str(markdown or "").strip():
        raise ValueError(f"{name or 'the document'} is empty")
    if len(markdown.encode("utf-8")) > MAX_BYTES:
        raise ValueError(f"{name or 'the document'} is larger than {MAX_BYTES // 1024} KB")


def _keep(name: str, markdown: str, digest: str) -> Path:
    folder = documents_dir() / f"{date.today().isoformat()}-{digest}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(markdown, encoding="utf-8", newline="\n")
    return path


def _send_file(target: str, path: Path, *, thread_id: int | None) -> None:
    import requests

    from navig.telegram.api import load_telegram_token

    fields: dict[str, Any] = {"chat_id": target, "disable_notification": "true"}
    if thread_id:
        fields["message_thread_id"] = str(thread_id)
    response = requests.post(
        f"https://api.telegram.org/bot{load_telegram_token()}/sendDocument",
        data=fields,
        files={"document": (path.name, path.read_bytes(), "text/markdown")},
        timeout=60,
    )
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(str(payload.get("description") or "sendDocument refused"))


def _send_text(target: str, title: str, body: str, *, silent: bool, thread_id: int | None) -> tuple[bool, bool]:
    """``(sent, whole)``: whether it arrived, and whether nothing was cut."""
    from navig.messaging.notify_operator import escape_html
    from navig.notify import telegram_routes
    from navig.telegram.api import api_call, load_telegram_token

    room = TELEGRAM_CHARS - len(title)
    payload: dict[str, Any] = {
        "chat_id": target,
        "rich_message": {"markdown": f"# {title}\n\n{clip(body, room)}"},
    }
    if silent:
        payload["disable_notification"] = True
    if thread_id:
        payload["message_thread_id"] = thread_id
    try:
        api_call(load_telegram_token(), "sendRichMessage", payload)
        return True, len(body) <= room
    except Exception as exc:  # noqa: BLE001 - an older Bot API server: the text still goes out
        # Type only: a requests error quotes the URL, and the URL holds the bot token.
        logger.info("rich document refused (%s), sending plain text", type(exc).__name__)
    outcome = telegram_routes.send(
        target, f"<b>{escape_html(title)}</b>\n\n{escape_html(clip(body, _CLASSIC_CHARS))}",
        silent=silent, thread_id=thread_id,
    )
    return bool(outcome.ok), len(body) <= _CLASSIC_CHARS


def _telegram_sender(type_key: str, title: str, body: str, path: Path):
    from navig.messaging.notify_operator import resolve_operator_chat_id
    from navig.notify import telegram_routes

    route = telegram_routes.get_route(type_key)
    target = str(route.chat_id) if route else (resolve_operator_chat_id() or "").strip()
    if not target:
        return None
    thread_id = route.thread_id if route else None

    def _send() -> bool:
        sent, whole = _send_text(target, title, body, silent=telegram_routes.is_silent(type_key),
                                 thread_id=thread_id)
        if not sent or whole:
            return sent
        try:
            _send_file(target, path, thread_id=thread_id)
        except Exception as exc:  # noqa: BLE001 - the text arrived; a retry would send it twice
            logger.warning("document %s: text sent, attachment failed (%s)", path.name,
                           type(exc).__name__)
        return True

    return _send


def publish_document(
    name: str, markdown: str, *, type_key: str = "report", title: str = ""
) -> dict[str, Any]:
    """Record and send one document from THIS install. See :func:`deliver` for the client side.

    The same document again within 15 minutes is a retry: ``{"skipped": "duplicate"}``.
    """
    from navig.notify import dedupe
    from navig.notify.publish import publish_sync

    _check(name, markdown, type_key)
    file_name = safe_name(name)
    heading, body = split_heading(markdown, fallback=Path(file_name).stem)
    shown = " ".join((title or heading).split())[:160]
    digest = hashlib.sha256(f"{type_key}\n{shown}\n{markdown}".encode()).hexdigest()[:12]
    key = f"document:{digest}"
    if not dedupe.claim(key, _RETRY_WINDOW_S):
        return {"type": type_key, "title": shown, "channels": [], "skipped": "duplicate"}
    try:
        path = _keep(file_name, markdown, digest)
        outcome = publish_sync(
            type_key, shown, clip(body, FEED_BODY_CHARS),
            telegram=_telegram_sender(type_key, shown, body, path),
            data={"format": "markdown"},
            media=[{"kind": "file", "path": str(path), "name": file_name}],
            dedupe=f"{key}:{date.today().isoformat()}",
        )
    except Exception:
        dedupe.release(key)
        raise
    channels = outcome.get("channels") or []
    if channels and not any(c.get("ok") for c in channels):
        dedupe.release(key)
    return {**outcome, "title": shown, "file": file_name}


def deliver(
    name: str, markdown: str, *, type_key: str = "report", title: str = ""
) -> dict[str, Any]:
    """Deliver a document from any machine: through the Brain when linked to one, else here.

    Raises ``ValueError`` for a document that cannot be sent and
    :class:`navig.brain.client.BrainUnavailable` when the Brain could not take it.
    """
    from navig.brain.client import BrainClient
    from navig.brain.link import read_brain_link_state

    _check(name, markdown, type_key)
    state = read_brain_link_state()
    if state.is_usable and state.link is not None:
        # Telegram and the upload both happen inside this one call.
        client = BrainClient(state.link, timeout=90.0)
        return client.notify_document(safe_name(name), markdown, type_key=type_key, title=title)
    if not state.is_absent:
        raise ValueError(f"cannot tell where to deliver: {state.describe()}")
    return publish_document(name, markdown, type_key=type_key, title=title)


def delivered(outcome: dict[str, Any]) -> bool:
    """Does the operator have it — in the Feed, on a channel, or from the first try?"""
    return bool(
        outcome.get("skipped") == "duplicate"
        or outcome.get("feed_id")
        or any(c.get("ok") for c in outcome.get("channels") or [])
    )
