"""The two conversations that used to start only in Telegram, started from NAVIG OS:
writing the evening journal (`POST /api/deck/journal`) and pasting a TikTok link
(`POST /api/deck/media/tiktok`). Both answer into the Feed."""

from __future__ import annotations

import asyncio
import sys
import types

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    assert str(store._db_path()).startswith(str(tmp_path)), store._db_path()
    store.init_db()
    from navig.notify import feed

    return feed, tmp_path


async def _post(path: str, handler, body):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    app = web.Application()
    app.router.add_post(path, handler)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(path, json=body)
        return resp.status, await resp.json()


# ── journal ───────────────────────────────────────────────────────────────────


@pytest.fixture
def journal_env(env, monkeypatch):
    from navig.gateway.deck.routes import journal_entry

    feed, tmp = env
    tracker = tmp / "space" / "habits.csv"
    tracker.parent.mkdir(parents=True)
    monkeypatch.setattr(journal_entry, "_tracker", lambda: tracker)

    async def _no_reflection(_entry):
        return None

    monkeypatch.setattr(journal_entry, "_reflect", _no_reflection)
    return journal_entry, feed, tracker


async def test_the_journal_is_written_from_navig_os_and_filed(journal_env):
    journal_entry, feed, tracker = journal_env
    status, body = await _post("/api/deck/journal", journal_entry.handle_journal_write,
                               {"text": "Shipped the Feed.", "day": "2026-12-13"})
    assert status == 200 and body["data"]["written"] is True
    journal_file = tracker.parent / "journal" / "2026-12-13.md"
    assert "Shipped the Feed." in journal_file.read_text(encoding="utf-8")
    assert feed.list_items()[0]["type"] == "journal_saved"
    # The same entry again writes nothing twice (Telegram redelivery rule).
    status, body = await _post("/api/deck/journal", journal_entry.handle_journal_write,
                               {"text": "Shipped the Feed.", "day": "2026-12-13"})
    assert status == 200 and body["data"]["written"] is False
    assert journal_file.read_text(encoding="utf-8").count("Shipped the Feed.") == 1


@pytest.mark.parametrize("body", [{}, {"text": "  "}, {"text": "x", "day": "13/12"}, {"text": "y" * 20_001}])
async def test_a_bad_journal_entry_is_refused(journal_env, body):
    journal_entry, feed, _tracker = journal_env
    status, _ = await _post("/api/deck/journal", journal_entry.handle_journal_write, body)
    assert status == 400 and feed.list_items() == []


# ── TikTok ────────────────────────────────────────────────────────────────────


@pytest.fixture
def tiktok_env(env, monkeypatch):
    """A fake tiktok_actions: the real one needs the navig-download plugin and the network."""
    feed, tmp = env
    fake = types.ModuleType("navig.telegram.tiktok_actions")
    fake.engine = types.SimpleNamespace(
        extract_url=lambda s: s if "tiktok.com/" in s else None,
        info=lambda url: {"title": "11 laws", "thumbnail": "https://cdn.example/c.jpg"},
        render_card=lambda meta: f"<b>{meta['title']}</b>",
    )
    fake._t = lambda key, **_: {"tiktok.download.caption": "Downloaded"}.get(key, key)

    async def _is_photo_post(url):
        return False

    fake._is_photo_post = _is_photo_post
    monkeypatch.setitem(sys.modules, "navig.telegram.tiktok_actions", fake)
    import navig.telegram as tg_pkg

    monkeypatch.setattr(tg_pkg, "tiktok_actions", fake, raising=False)
    from navig.gateway.deck.routes import tiktok_feed

    return tiktok_feed, feed


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_a_pasted_link_answers_202_and_its_card_lands_in_the_feed(tiktok_env):
    tiktok_feed, feed = tiktok_env
    status, body = await _post("/api/deck/media/tiktok", tiktok_feed.handle_tiktok_from_os,
                               {"url": "https://www.tiktok.com/@a/video/1", "action": "card"})
    assert status == 202 and body["data"]["queued"] is True
    await _settle()
    (item,) = feed.list_items()
    assert item["type"] == "tiktok" and item["title"] == "11 laws"
    assert item["data"]["media"] == [{"kind": "image", "url": "https://cdn.example/c.jpg"}]


async def test_a_failed_action_is_filed_not_silent(tiktok_env, monkeypatch):
    tiktok_feed, feed = tiktok_env
    import navig.telegram.tiktok_actions as fake

    def boom(url):
        raise RuntimeError("bot wall")

    monkeypatch.setattr(fake.engine, "info", boom)
    status, _ = await _post("/api/deck/media/tiktok", tiktok_feed.handle_tiktok_from_os,
                            {"url": "https://www.tiktok.com/@a/video/2"})
    assert status == 202
    await _settle()
    assert "failed" in feed.list_items()[0]["title"]


@pytest.mark.parametrize("body", [{"url": "https://example.com/x"}, {"url": "https://www.tiktok.com/@a/video/1", "action": "delete"}])
async def test_not_a_tiktok_link_or_an_unknown_action_is_refused(tiktok_env, body):
    tiktok_feed, feed = tiktok_env
    status, _ = await _post("/api/deck/media/tiktok", tiktok_feed.handle_tiktok_from_os, body)
    assert status == 400 and feed.list_items() == []


async def test_without_navig_download_it_says_so(env, monkeypatch):
    # `from navig.telegram import tiktok_actions` reads the PACKAGE attribute first:
    # once any earlier test imported the real module, a None in sys.modules alone
    # is not enough — and the real module would run the real engine (the network).
    import navig.telegram as tg_pkg

    monkeypatch.delattr(tg_pkg, "tiktok_actions", raising=False)
    monkeypatch.setitem(sys.modules, "navig.telegram.tiktok_actions", None)  # import → ImportError
    from navig.gateway.deck.routes import tiktok_feed

    status, body = await _post("/api/deck/media/tiktok", tiktok_feed.handle_tiktok_from_os,
                               {"url": "https://www.tiktok.com/@a/video/1"})
    assert status == 503 and "navig-download" in body["error"]


async def test_a_slow_reflection_never_holds_the_save(journal_env, monkeypatch):
    """NAVIG OS aborts a request after 15 s; the reflection is an LLM call. The save
    answers at once and the read-back is filed in the Feed when it is ready."""
    journal_entry, feed, _tracker = journal_env
    release = asyncio.Event()

    async def _slow(_entry):
        await release.wait()
        return "You wrote about shipping."

    monkeypatch.setattr(journal_entry, "_reflect", _slow)
    status, body = await asyncio.wait_for(
        _post("/api/deck/journal", journal_entry.handle_journal_write,
              {"text": "Shipped the Feed after a long day.", "day": "2026-12-14"}),
        timeout=5,
    )
    assert status == 200 and body["data"]["reflecting"] is True
    assert [i["type"] for i in feed.list_items()] == ["journal_saved"]
    release.set()
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(feed.list_items()) == 2:
            break
    assert feed.list_items()[0]["type"] == "journal_reflection"


@pytest.mark.parametrize(
    "analysis, speech_error, expected",
    [
        ((None, None, "ffmpeg_unavailable"), None, "tiktok.err.no_ffmpeg"),
        ((None, None, "ocr_unavailable"), None, "ocr-missing"),
        (("", "", None), "boom", "tg.tt.speech_failed"),
    ],
)
async def test_an_unreadable_clip_is_never_filed_as_empty(
    tiktok_env, monkeypatch, tmp_path, analysis, speech_error, expected
):
    import contextlib

    import navig.telegram.tiktok_actions as fake
    from navig.gateway.channels import telegram_catalog_analyzer as analyzer

    @contextlib.asynccontextmanager
    async def _fetched(url):
        yield types.SimpleNamespace(path=str(tmp_path / "clip.mp4"))

    async def _analyze(path, *, status=None, **_):
        if speech_error and status is not None:
            status["speech_error"] = speech_error
        return analysis

    monkeypatch.setattr(analyzer, "analyze_video_file", _analyze)
    fake._fetched = _fetched
    fake._language = lambda: ""
    fake._OCR_FRAMES = 1
    fake._word = lambda s: s
    fake._ocr_caveat = lambda s: "ocr-missing" if analysis[2] == "ocr_unavailable" else ""
    fake._video_speech_caveat = lambda s: ""
    tiktok_feed, feed = tiktok_env
    status, _ = await _post("/api/deck/media/tiktok", tiktok_feed.handle_tiktok_from_os,
                            {"url": "https://www.tiktok.com/@a/video/3", "action": "transcript"})
    assert status == 202
    await _settle()
    (item,) = feed.list_items()
    assert expected in item["body"]
