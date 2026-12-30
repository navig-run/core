"""A Markdown document reaches NAVIG OS and Telegram, readable in both, and is served on a click."""

from __future__ import annotations

import json

import pytest

MD = "# Weekly report\n\n- [x] done\n- [ ] next\n"


@pytest.fixture
def wire(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    from navig.notify import document, store

    monkeypatch.setattr(store, "_initialised", None)
    assert str(store._db_path()).startswith(str(tmp_path)), store._db_path()
    store.init_db()
    calls: list[tuple] = []
    monkeypatch.setattr("navig.messaging.notify_operator.resolve_operator_chat_id", lambda: "42")
    monkeypatch.setattr("navig.telegram.api.load_telegram_token", lambda *a, **k: "tok")
    monkeypatch.setattr("navig.telegram.api.api_call",
                        lambda token, method, payload=None, **k: calls.append((method, payload)) or {"ok": True})
    monkeypatch.setattr(document, "_send_file", lambda target, path, **k: calls.append(("file", path)))
    return calls


def test_the_feed_row_carries_the_text_and_a_file_that_is_served(wire):
    from navig.gateway.deck.routes.notify import feed_media_file
    from navig.notify import document, feed

    outcome = document.deliver("../../WEEKLY.md", MD)
    row = feed.get(outcome["feed_id"])
    assert (row["title"], row["data"]["format"]) == ("Weekly report", "markdown")
    assert row["body"].startswith("- [x] done")
    path, mime = feed_media_file(row, 0)
    assert mime == "text/markdown" and path.name == "WEEKLY.md"
    assert path.read_text(encoding="utf-8") == MD


def test_telegram_gets_rich_markdown_and_no_file_beside_the_same_text(wire):
    from navig.notify import document

    outcome = document.deliver("w.md", MD)
    assert {"channel": "telegram", "ok": True}.items() <= next(
        c for c in outcome["channels"] if c["channel"] == "telegram").items()
    ((method, payload),) = wire
    assert method == "sendRichMessage" and payload["chat_id"] == "42"
    assert payload["rich_message"]["markdown"] == MD.strip()


def test_a_text_that_was_cut_comes_with_its_file(wire):
    from navig.notify import document

    document.deliver("w.md", MD + "word " * document.TELEGRAM_CHARS)
    (method, _payload), (kind, path) = wire
    assert method == "sendRichMessage" and kind == "file" and path.name == "w.md"


def test_a_server_without_rich_messages_still_delivers_the_text(wire, monkeypatch):
    from types import SimpleNamespace

    from navig.notify import document, telegram_routes

    def refuse(*a, **k):
        raise RuntimeError("method not found")

    plain = []
    monkeypatch.setattr("navig.telegram.api.api_call", refuse)
    monkeypatch.setattr(telegram_routes, "send",
                        lambda target, text, **k: plain.append(text) or SimpleNamespace(ok=True))
    document.deliver("w.md", "# A & B\n\n<b>x</b>")
    assert plain == ["<b>A &amp; B</b>\n\n&lt;b&gt;x&lt;/b&gt;"]


def test_a_failed_attachment_does_not_fail_the_message(wire, monkeypatch):
    from navig.notify import document

    def refuse(*a, **k):
        raise RuntimeError("too big")

    monkeypatch.setattr(document, "_send_file", refuse)
    outcome = document.deliver("w.md", MD + "word " * document.TELEGRAM_CHARS)
    assert next(c for c in outcome["channels"] if c["channel"] == "telegram")["ok"] is True


def test_a_retry_is_not_a_second_message(wire):
    from navig.notify import document

    document.deliver("w.md", MD)
    again = document.deliver("w.md", MD)
    assert again["skipped"] == "duplicate" and document.delivered(again)
    assert len(wire) == 1
    assert document.deliver("w.md", MD + "changed")["feed_id"]


@pytest.mark.parametrize("markdown, type_key", [("  ", "report"), (MD, "nope"), ("x" * 1_100_000, "report")],
                         ids=["empty", "unknown type", "too large"])
def test_what_cannot_be_sent_is_refused_before_anything_happens(wire, markdown, type_key):
    from navig.notify import document

    with pytest.raises(ValueError):
        document.deliver("w.md", markdown, type_key=type_key)
    assert wire == []


@pytest.mark.parametrize("raw, name", [
    ("C:\\x\\Plan.md", "Plan.md"), ("../../etc/passwd", "passwd.md"), ("..", "document.md"),
    ("a:b?.MD", "a-b.md"), ("", "document.md"),
])
def test_names_are_bare_markdown_files(raw, name):
    from navig.notify.document import safe_name

    assert safe_name(raw) == name


def test_clip_closes_an_open_code_fence():
    from navig.notify.document import clip

    assert clip("short", 10) == "short"
    cut = clip("intro\n\n```\n" + "line\n" * 100, 200)
    assert cut.count("```") == 2 and cut.endswith("…")


def _link(tmp_path, monkeypatch, text):
    link = tmp_path / "link.json"
    link.write_text(text, encoding="utf-8")
    monkeypatch.setenv("NAVIG_BRAIN_LINK_FILE", str(link))


def test_a_linked_machine_hands_it_to_the_brain(wire, tmp_path, monkeypatch):
    from navig.brain.client import BrainClient
    from navig.notify import document, feed

    _link(tmp_path, monkeypatch, json.dumps({
        "url": "https://brain.example.invalid", "brainName": "b", "deviceId": "d", "token": "t",
        "linkedAt": 1792534071980, "version": 1}))
    sent = {}
    monkeypatch.setattr(BrainClient, "_post",
                        lambda self, path, body, **k: sent.update(path=path, body=body) or {"feed_id": "f1"})
    outcome = document.deliver("w.md", MD, type_key="briefing")
    assert document.delivered(outcome) and sent["path"] == "/notify/document"
    assert sent["body"] == {"name": "w.md", "markdown": MD, "type": "briefing", "title": ""}
    assert wire == [] and feed.list_items(limit=5) == []


def test_an_unreadable_link_is_an_error_not_a_local_copy(wire, tmp_path, monkeypatch):
    from navig.notify import document

    _link(tmp_path, monkeypatch, "{broken")
    with pytest.raises(ValueError, match="where to deliver"):
        document.deliver("w.md", MD)
    assert wire == []


def test_the_command_reports_success_and_failure(wire, tmp_path):
    from typer.testing import CliRunner

    from navig.commands.notify import notify_app

    good, empty = tmp_path / "w.md", tmp_path / "e.md"
    good.write_text(MD, encoding="utf-8")
    empty.write_text("", encoding="utf-8")
    run = CliRunner().invoke
    result = run(notify_app, ["document", str(good), "--json"])
    assert result.exit_code == 0 and json.loads(result.output)["file"] == "w.md"
    assert run(notify_app, ["document", str(empty)]).exit_code == 1
    assert run(notify_app, ["document", str(tmp_path / "gone.md")]).exit_code == 1
