"""`GET /api/deck/notify/feed/{id}/media/{n}` serves a row's file to NAVIG OS — and
ONLY files inside NAVIG's own media folders: a row is data any producer wrote, so
the route must never become a reader for any file on the brain."""

from __future__ import annotations

import base64

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    from navig.notify import store

    monkeypatch.setattr(store, "_initialised", None)
    assert str(store._db_path()).startswith(str(tmp_path)), store._db_path()
    store.init_db()
    from navig.notify import feed
    from navig.platform.paths import media_dir

    videos = media_dir("videos")
    assert str(videos).startswith(str(tmp_path)), videos
    videos.mkdir(parents=True)
    clip = videos / "clip.mp4"
    clip.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    secret = tmp_path / "secret.txt"
    secret.write_text("token", encoding="utf-8")
    return feed, clip, secret, tmp_path


def _row(feed, *paths: str):
    return feed.append("tiktok", "a video", data={"media": [{"kind": "video", "path": p} for p in paths]})


def test_a_kept_download_is_served(env):
    from navig.gateway.deck.routes.notify import feed_media_file

    feed, clip, _secret, _tmp = env
    item = feed.get(_row(feed, str(clip))["id"])
    path, mime = feed_media_file(item, 0)
    assert path == clip.resolve() and mime == "video/mp4"


@pytest.mark.parametrize(
    "make_path, error",
    [
        (lambda clip, secret, tmp: str(secret), PermissionError),  # outside the media folders
        (lambda clip, secret, tmp: str(clip.parent / ".." / ".." / "secret.txt"), PermissionError),
        (lambda clip, secret, tmp: str(clip.with_suffix(".txt")), PermissionError),  # not media
        (lambda clip, secret, tmp: str(clip.parent / "gone.mp4"), LookupError),
    ],
)
def test_anything_else_is_refused(env, make_path, error):
    from navig.gateway.deck.routes.notify import feed_media_file

    feed, clip, secret, tmp = env
    item = feed.get(_row(feed, make_path(clip, secret, tmp))["id"])
    with pytest.raises(error):
        feed_media_file(item, 0)


def test_a_bad_index_or_a_url_only_media_is_not_found(env):
    from navig.gateway.deck.routes.notify import feed_media_file

    feed, clip, _secret, _tmp = env
    item = feed.get(_row(feed, str(clip))["id"])
    with pytest.raises(LookupError):
        feed_media_file(item, 3)
    url_only = feed.get(feed.append("tiktok", "x", data={"media": [{"kind": "image", "url": "https://x"}]})["id"])
    with pytest.raises(LookupError):
        feed_media_file(url_only, 0)


async def _get(path: str):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck.routes.notify import handle_notify_feed_media

    app = web.Application()
    app.router.add_get("/api/deck/notify/feed/{id}/media/{n}", handle_notify_feed_media)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get(path)
        return resp.status, await resp.json()


async def test_the_route_returns_the_bytes_and_refuses_with_the_right_status(env, monkeypatch):
    feed, clip, secret, _tmp = env
    good = _row(feed, str(clip))["id"]
    status, body = await _get(f"/api/deck/notify/feed/{good}/media/0")
    assert status == 200 and body["data"]["mime"] == "video/mp4"
    assert base64.b64decode(body["data"]["base64"]) == clip.read_bytes()

    bad = _row(feed, str(secret))["id"]
    status, body = await _get(f"/api/deck/notify/feed/{bad}/media/0")
    assert status == 403 and "token" not in str(body)
    assert (await _get("/api/deck/notify/feed/nope/media/0"))[0] == 404
    assert (await _get(f"/api/deck/notify/feed/{good}/media/x"))[0] == 400

    from navig.gateway.deck.routes import notify as routes

    monkeypatch.setattr(routes, "FEED_MEDIA_MAX_BYTES", 4)
    status, body = await _get(f"/api/deck/notify/feed/{good}/media/0")
    assert status == 413 and body["size"] == clip.stat().st_size
