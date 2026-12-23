"""Paste a TikTok link in NAVIG OS — the link card, download and transcript
without Telegram.

    POST /api/deck/media/tiktok   {url, action: "card" | "download" | "transcript"}

The same engine as the Telegram buttons (``navig.telegram.tiktok_actions`` over the
navig-download plugin), but the answer goes to the Feed instead of a chat. A
download or a transcript takes seconds to minutes, so the route answers 202 at
once and the result arrives in the Feed live (the ``feed_item`` event); a failure
is filed there too, so nothing ends in silence. 503 when navig-download is not
installed.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

try:
    from aiohttp import web
except ImportError:  # pragma: no cover
    web = None

logger = logging.getLogger(__name__)

ACTIONS = ("card", "download", "transcript")


def _err(msg: str, status: int = 400) -> "web.Response":
    return web.json_response({"ok": False, "error": msg}, status=status)


async def _note(type_key: str, title: str, body: str = "", **kw: Any) -> None:
    from navig.notify.publish import plain_text, record_reply

    await record_reply(type_key, plain_text(title)[:160] or "TikTok", plain_text(body), **kw)


async def _card(ta, url: str) -> None:
    meta = await asyncio.wait_for(asyncio.to_thread(ta.engine.info, url), timeout=30)
    cover = str((meta or {}).get("thumbnail") or "").strip()
    await _note(
        "tiktok",
        str(meta.get("title") or meta.get("description") or "TikTok"),
        f"{ta.engine.render_card(meta)}\n{url}",
        media=[{"kind": "image", "url": cover}] if cover.startswith("https://") else None,
    )


async def _download(ta, url: str) -> None:
    if await ta._is_photo_post(url):
        await _note("tiktok", "Photo post", f"{url}\nA slideshow has no video to download — open it in Telegram or on TikTok.")
        return
    async with ta._fetched(url) as clip:
        saved = clip.keep("videos")
    import os

    await _note(
        "tiktok",
        ta._t("tiktok.download.caption"),
        url,
        media=[{"kind": "video", "path": saved, "name": os.path.basename(saved)}],
    )


async def _transcript(ta, url: str) -> None:
    from pathlib import Path

    from navig.core.ocr import language_override
    from navig.gateway.channels.telegram_catalog_analyzer import analyze_video_file

    read_status: dict = {}
    async with ta._fetched(url) as clip:
        with language_override(ta._language()):
            spoken, on_screen, note = await analyze_video_file(
                Path(clip.path), language=ta._language() or None,
                max_ocr_frames=ta._OCR_FRAMES, auto_detect=True, status=read_status,
            )
    title = ta._t("tiktok.transcript.title")
    # "Nothing found" and "I had no tool to look with" are different answers: the
    # same notes and caveats the Telegram transcript reports.
    if note == "ffmpeg_unavailable":
        await _note("transcript", title, f"{ta._t('tiktok.err.no_ffmpeg')}\n\n{url}")
        return
    sections = []
    if (spoken or "").strip():
        sections.append(f"Spoken\n{spoken.strip()}")
    if (on_screen or "").strip():
        sections.append(f"On-screen text\n{on_screen.strip()}")
    speech_caveat = ""
    if not (spoken or "").strip():
        error = read_status.get("speech_error")
        speech_caveat = (
            ta._t("tg.tt.speech_failed", subject=ta._word("Speech"), error=error)
            if error
            else ta._video_speech_caveat(ta._word("Speech"))
        )
    caveat = " ".join(x for x in (ta._ocr_caveat(ta._word("On-screen text")), speech_caveat) if x)
    if not sections:
        empty = "no_speech" if note == "ocr_unavailable" else "nothing_video"
        sections.append(ta._t(f"tiktok.transcript.{empty}"))
    if caveat:
        sections.append(caveat)
    await _note("transcript", title, "\n\n".join(sections) + f"\n\n{url}")


async def _run(action: str, url: str) -> None:
    from navig.telegram import tiktok_actions as ta

    worker = {"card": _card, "download": _download, "transcript": _transcript}[action]
    try:
        await worker(ta, url)
    except Exception as exc:  # noqa: BLE001 — the failure is filed, never silent
        logger.warning("tiktok %s from NAVIG OS failed: %s", action, exc)
        await _note("tiktok", f"TikTok {action} failed", f"{url}\n{type(exc).__name__}: {exc}")


async def handle_tiktok_from_os(request: "web.Request") -> "web.Response":
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return _err("body must be a JSON object")
    action = str(body.get("action") or "card")
    if action not in ACTIONS:
        return _err(f"action must be one of {', '.join(ACTIONS)}")
    raw = str(body.get("url") or body.get("value") or "").strip()
    try:
        from navig.telegram import tiktok_actions as ta
    except ImportError:
        return _err("TikTok needs the navig-download plugin (navig plugin install navig-download)", 503)
    url = ta.engine.extract_url(raw)
    if not url:
        return _err("that is not a TikTok link")
    from navig.core.background import spawn

    spawn(_run(action, url), name=f"tiktok-os-{action}")
    return web.json_response({"ok": True, "data": {"queued": True, "action": action, "url": url}}, status=202)
