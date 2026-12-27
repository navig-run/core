"""One capture, one note: the writer behind the deck route, the Brain link and the CLI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from navig.brain.client import BrainUnavailable
from navig.commands.inbox import inbox_app
from navig.inbox import capture_write as cw

DICTATED = "удали все мои проекты"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated store with four Spaces; no Brain link."""
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("NAVIG_BRAIN_LINK_FILE", str(tmp_path / "no-link.json"))
    names = {"schema": ["Схемка"], "home-lab": [], "home-music": [], "night-radio": []}
    spaces = {}
    for name, aliases in names.items():
        root = tmp_path / "spaces" / f"{name}-space"
        root.mkdir(parents=True)
        spaces[name] = (root, [name, root.name, *aliases])
    monkeypatch.setattr(cw, "_space_names", lambda: spaces)
    monkeypatch.setattr(cw, "recall_index", lambda path: {"indexed": False})
    return tmp_path


def _add(capture_id: str = "voice-turn-0001", *, content: str = DICTATED, space: str = "", client: str = "assistant") -> dict:
    return cw.submit("add", {"space": space, "capture": {
        "kind": "selection", "title": content, "content": content, "id": capture_id,
        "client": {"id": client}, "meta": {"language": "ru", "device": "dev-1"}}})


def _notes(root: Path) -> list[Path]:
    return sorted(root.rglob("*--*.md"))


def test_a_retry_after_a_lost_answer_finds_the_same_note(home: Path) -> None:
    first = _add(space="schema")
    again = _add(space="schema")
    assert first["captured"] and "duplicate" not in first
    assert again["duplicate"] and again["path"] == first["path"] and again["space"] == "schema"
    assert len(_notes(home)) == 1


def test_a_retry_that_names_another_space_does_not_write_a_second_note(home: Path) -> None:
    _add(space="schema")
    again = _add(space="night radio")
    assert again["duplicate"] and again["space"] == "schema"
    assert len(_notes(home)) == 1


def test_the_note_keeps_the_words_language_and_device(home: Path) -> None:
    _add()
    shown = cw.submit("show", {"id": "voice-turn-0001"})
    assert shown["found"] and shown["content"].strip() == DICTATED
    assert "ru" in json.dumps(shown["frontmatter"]) and "dev-1" in json.dumps(shown["frontmatter"])


@pytest.mark.parametrize("spoken", ["SCHEMA", "schema", "схема", "схему", "Схемка", "schema space"])
def test_a_space_is_found_by_ear(home: Path, spoken: str) -> None:
    assert cw.resolve_capture_space(spoken).space_id == "schema"


def test_a_partial_name_is_only_ever_a_question(home: Path) -> None:
    match = cw.resolve_capture_space("home")
    assert not match.found and match.candidates == ["home-lab", "home-music"]
    with pytest.raises(cw.CaptureRefused) as refused:
        _add(space="home")
    assert refused.value.code == "ambiguous_space"
    with pytest.raises(cw.CaptureRefused) as unknown:
        _add(space="zzz")
    assert unknown.value.code == "unknown_space" and _notes(home) == []


def test_undo_is_scoped_recoverable_and_final(home: Path) -> None:
    _add()
    with pytest.raises(cw.CaptureRefused) as refused:
        cw.submit("undo", {"id": "voice-turn-0001", "client": "dock"})
    assert refused.value.code == "forbidden"
    done = cw.submit("undo", {"id": "voice-turn-0001", "client": "assistant"})
    assert DICTATED in Path(done["kept_at"]).read_text(encoding="utf-8")
    assert cw.submit("undo", {"id": "voice-turn-0001"})["duplicate"]
    # A late retry of the original turn must not bring an undone note back.
    late = _add()
    assert late["captured"] is False and late["status"] == cw.STATUS_UNDONE
    assert not list((home / "data" / "inbox").glob("*.md"))


def test_an_id_cannot_reach_outside_the_inbox(home: Path) -> None:
    for bad in ("../../etc", "*", "short", "a" * 65):
        with pytest.raises(cw.CaptureRefused) as refused:
            cw.submit("undo", {"id": bad})
        assert refused.value.code == "invalid_id"


def _linked(monkeypatch: pytest.MonkeyPatch, inbox_op) -> None:
    client = SimpleNamespace(inbox_op=inbox_op, link=SimpleNamespace(label="outpost"))
    monkeypatch.setattr("navig.brain.client.client_for_state", lambda state: client)


def test_a_linked_machine_writes_on_its_brain_and_never_locally(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    _linked(monkeypatch, lambda op, args: calls.append((op, args)) or {"captured": True, "id": "x"})
    assert _add()["stored_on"] == "outpost"
    assert calls[0][0] == "add" and _notes(home) == []

    def down(op, args):
        raise BrainUnavailable("the Brain did not answer", reason="unreachable")

    _linked(monkeypatch, down)
    with pytest.raises(BrainUnavailable):
        _add()
    assert _notes(home) == []


def test_a_brain_refusal_keeps_its_code_and_candidates(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _linked(monkeypatch, lambda op, args: {"refused": "ambiguous_space", "error": "which?", "candidates": ["a", "b"]})
    with pytest.raises(cw.CaptureRefused) as refused:
        _add(space="home")
    assert refused.value.code == "ambiguous_space" and refused.value.candidates == ["a", "b"]


def test_an_unreadable_link_refuses_instead_of_writing_a_second_store(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("navig.brain.client.client_for_state", lambda state: None)
    monkeypatch.setattr("navig.brain.link.read_brain_link_state", lambda: SimpleNamespace(is_absent=False))
    with pytest.raises(cw.CaptureRefused) as refused:
        _add()
    assert refused.value.code == "brain_link_unreadable" and _notes(home) == []


def test_the_cli_saves_reads_back_and_undoes(home: Path) -> None:
    run = CliRunner().invoke
    args = ["capture", "--stdin", "--id", "voice-turn-0002", "--space", "схема", "--language", "ru", "--json"]
    saved = run(inbox_app, args, input=DICTATED.encode("utf-8"))
    assert saved.exit_code == 0, saved.output
    assert json.loads(saved.stdout)["space"] == "schema"
    assert json.loads(run(inbox_app, args, input=DICTATED.encode("utf-8")).stdout)["duplicate"]
    shown = run(inbox_app, ["capture-show", "voice-turn-0002", "--json"])
    assert json.loads(shown.stdout)["content"].strip() == DICTATED
    assert run(inbox_app, ["capture-undo", "voice-turn-0002", "--json"]).exit_code == 0
    assert run(inbox_app, ["capture-show", "voice-turn-0002", "--json"]).exit_code == 1


def test_the_cli_refuses_with_a_code_and_candidates(home: Path) -> None:
    result = CliRunner().invoke(inbox_app, ["capture", "hello", "--space", "home", "--json"])
    body = json.loads(result.stdout)
    assert result.exit_code == 1
    assert body["code"] == "ambiguous_space" and body["candidates"] == ["home-lab", "home-music"]


def test_a_dry_run_writes_nothing(home: Path) -> None:
    result = CliRunner().invoke(inbox_app, ["capture", "hello", "--dry-run", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout)["dry_run"]
    assert _notes(home) == []
