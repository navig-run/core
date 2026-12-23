"""A multi-media send must not hold every attachment's bytes at once.

``_send_with_attachments`` resolves every item before the first Bot API call so an
unresolvable one fails the whole send while it is still retry-safe. It used to do that by
materialising each payload as ``bytes`` into one list, so a batch of large videos held the
SUM of their sizes in the gateway's memory. The preflight now proves resolvability without
keeping payloads: a path is checked, a URL is spooled to a temp file, and each item is
loaded right before its own dispatch.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from navig.messaging.adapters.telegram_adapter import TelegramMessagingAdapter

pytestmark = pytest.mark.asyncio


def _adapter():
    adapter = TelegramMessagingAdapter()
    bot = MagicMock()
    bot._session = None
    bot.send_video = AsyncMock(side_effect=lambda *a, **k: {"message_id": 1})
    adapter._bot = bot
    return adapter, bot


async def test_path_payloads_are_loaded_one_at_a_time(tmp_path, monkeypatch):
    adapter, _bot = _adapter()
    files = []
    for n in range(3):
        f = tmp_path / f"clip{n}.mp4"
        f.write_bytes(bytes([n]) * 32)
        files.append(f)

    held: list[int] = []
    live = {"count": 0}
    real_load = adapter._attachment_bytes

    async def _load(att):
        live["count"] += 1
        held.append(live["count"])
        return await real_load(att)

    async def _dispatch(chat_id, att, data, caption):
        live["count"] -= 1
        return "1"

    monkeypatch.setattr(adapter, "_attachment_bytes", _load)
    monkeypatch.setattr(adapter, "_dispatch_attachment", _dispatch)

    receipt = await adapter.send_message(
        "42", "caption", [{"path": str(f), "kind": "video", "filename": f.name} for f in files]
    )

    assert receipt.ok is True
    assert held == [1, 1, 1], f"payloads were held together before dispatch: {held}"


async def test_a_missing_path_still_fails_before_anything_is_sent(tmp_path):
    adapter, bot = _adapter()
    good = tmp_path / "a.mp4"
    good.write_bytes(b"x")

    receipt = await adapter.send_message(
        "42",
        "caption",
        [
            {"path": str(good), "kind": "video", "filename": "a.mp4"},
            {"path": str(tmp_path / "missing.mp4"), "kind": "video", "filename": "b.mp4"},
        ],
    )

    assert receipt.ok is False
    bot.send_video.assert_not_called()


async def test_url_payloads_are_spooled_and_cleaned_up(monkeypatch):
    adapter, bot = _adapter()
    import navig.messaging.attachments as attachments_mod

    real = attachments_mod.attachment_bytes
    fetched: list[str] = []

    async def _fake(att, session=None):
        if att.get("url"):
            fetched.append(att["url"])
            return b"remote-bytes"
        return await real(att, session)

    monkeypatch.setattr(attachments_mod, "attachment_bytes", _fake)
    sent_payloads: list[bytes] = []
    bot.send_video = AsyncMock(
        side_effect=lambda chat_id, data, **k: sent_payloads.append(data) or {"message_id": 3}
    )
    spooled: list[str] = []
    real_preflight = adapter._preflight_attachment

    async def _spy(att, sp):
        out = await real_preflight(att, sp)
        spooled.extend(sp)
        return out

    monkeypatch.setattr(adapter, "_preflight_attachment", _spy)

    receipt = await adapter.send_message(
        "42", "caption", [{"url": "https://example.com/v.mp4", "kind": "video", "filename": "v.mp4"}]
    )

    assert receipt.ok is True
    assert fetched == ["https://example.com/v.mp4"], "the URL was fetched more than once"
    assert sent_payloads == [b"remote-bytes"]
    assert spooled and not any(os.path.exists(p) for p in spooled), "temp spool leaked"
