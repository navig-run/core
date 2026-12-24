"""``navig notify incident`` and ``navig notify preview``: what a watcher script calls."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig.commands.notify import _gallery, notify_app


@pytest.fixture
def pushes(tmp_path, monkeypatch):
    """Everything handed to Telegram; nothing leaves the process."""
    from navig.notify import telegram_routes
    from navig.telegram import api

    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    calls: list[tuple[str, dict]] = []

    def record(method, payload, *a, **kw):
        calls.append((method, payload))
        return {"ok": True, "result": {"message_id": 5}}

    monkeypatch.setattr(telegram_routes, "_call", record)
    monkeypatch.setattr(api, "_load_telegram_token", lambda: "")
    monkeypatch.setattr(api, "_api_call", lambda token, method, payload, **kw: record(method, payload))
    return calls


def _run(*args):
    return CliRunner().invoke(notify_app, list(args))


def test_incident_reports_and_closes_one_incident(pushes):
    first = _run("incident", "web-1", "--check", "nginx=restarting 12", "--check", "disk=91%", "--json")
    opened = json.loads(first.output)
    assert opened["state"] == "firing"
    assert sorted(c["name"] for c in opened["checks"]) == ["disk", "nginx"]

    again = json.loads(_run("incident", "web-1", "--check", "nginx=restarting 40", "--check", "disk=93%", "--json").output)
    assert again["id"] == opened["id"]

    closed = json.loads(_run("incident", "web-1", "--ok", "--json").output)
    assert closed["id"] == opened["id"] and closed["state"] == "recovered"


@pytest.mark.parametrize("args", [[], ["--ok", "--check", "disk"]])
def test_incident_needs_exactly_one_verdict(pushes, args):
    assert _run("incident", "web-1", *args).exit_code == 1
    assert pushes == []


def test_ok_on_a_healthy_host_opens_nothing(pushes):
    res = _run("incident", "web-1", "--ok")
    assert res.exit_code == 0 and "no open incident" in res.output
    assert pushes == []


def test_preview_covers_every_type_and_sends_nothing(pushes, tmp_path, monkeypatch):
    from navig.notify import feed
    from navig.notify.types import TYPE_KEYS

    rows = json.loads(_run("preview", "--json").output)
    assert {r["type"] for r in rows} >= set(TYPE_KEYS)
    assert all(r["text"].strip() for r in rows)

    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path))
    assert _run("preview", "--out", "samples.html").exit_code == 0
    page = (tmp_path / "samples.html").read_text(encoding="utf-8")
    assert page.count("<article") == len(rows)
    assert pushes == [] and feed.list_items(limit=5) == []


def test_preview_refuses_an_unknown_type(pushes):
    assert _run("preview", "nope").exit_code == 1


def test_the_gallery_escapes_names():
    page = _gallery([{"label": "<b>x", "type": "t", "category": "c", "html": "ok", "buttons": [["<i>"]]}])
    assert "<b>x" not in page and "<i>" not in page
