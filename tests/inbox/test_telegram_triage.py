"""Triage: destinations from a real space anatomy, the auto-file gate, and undo.

These tests stub only the model layer (``use_llm=False``) — every other path is
the real one: real folders under ``tmp_path``, the real SQLite store, the real
copy and sidecar, and the real callback encoding the Telegram card emits.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from navig.gateway.channels import telegram_extensions as tx
from navig.inbox import triage as T
from navig.inbox.destinations import list_destinations
from navig.inbox.store import InboxStore
from navig.telegram import telegram_triage as TT


@pytest.fixture
def space(tmp_path: Path) -> Path:
    """A space with the anatomy the install actually has (plus a repo to ignore)."""
    root = tmp_path / "space"
    for rel in (".media/branding", ".media/images", ".media/handoff", ".lab", "docs", "sources"):
        (root / rel).mkdir(parents=True)
    (root / ".navig" / "inbox").mkdir(parents=True)
    # A checked-out repo inside .media must never become a destination…
    repo = root / ".media" / "some-repo"
    (repo / "objects").mkdir(parents=True)
    (repo / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
    (repo / "config").write_text("[core]", encoding="utf-8")
    # …and a build-output dump must never become one either.
    (root / ".media" / "navig-images").mkdir()
    return root


@pytest.fixture
def store(tmp_path: Path) -> InboxStore:
    return InboxStore(tmp_path / "inbox.db")


def _dests(space: Path) -> list:
    return list_destinations(space, space="demo")


def _ctx(**overrides) -> T.SourceContext:
    base = {
        "chat_id": 5,
        "message_id": 9,
        "media_id": 3,
        "filename": "file_0.png",
        "mime": "image/png",
        "size": 1234,
        "source_path": "",
    }
    base.update(overrides)
    return T.SourceContext(**base)


# ── Destinations ─────────────────────────────────────────────


def test_destinations_come_from_the_space_anatomy(space: Path) -> None:
    kinds = {d.kind for d in _dests(space)}
    assert {"docs", "branding", "images", "handoff", "lab", "sources"} <= kinds
    # Offered on demand because .media exists (created on the first filing).
    assert {"generated", "videos", "audio"} <= kinds


def test_repos_and_artifacts_are_not_destinations(space: Path) -> None:
    kinds = {d.kind for d in _dests(space)}
    assert "some-repo" not in kinds
    assert "navig-images" not in kinds


def test_relpath_is_the_label_and_points_inside_the_space(space: Path) -> None:
    branding = next(d for d in _dests(space) if d.kind == "branding")
    assert branding.relpath == ".media/branding"
    assert branding.path == space / ".media" / "branding"
    assert branding.exists


def test_routes_yaml_can_rename_and_describe_a_destination(space: Path) -> None:
    routes = space / ".navig" / "inbox" / "routes.yaml"
    routes.write_text(
        "triage:\n"
        "  min_confidence: 0.9\n"
        "  kinds:\n"
        "    logos:\n"
        "      path: .media/branding\n"
        "      description: brand marks only\n",
        encoding="utf-8",
    )
    dests = _dests(space)
    logos = next(d for d in dests if d.kind == "logos")
    assert logos.relpath == ".media/branding"
    assert logos.description == "brand marks only"
    # The conventional `branding` kind does not also claim the same folder.
    assert not [d for d in dests if d.kind == "branding"]
    assert T.space_knobs(space).get("min_confidence") == 0.9


def test_a_link_is_kept_lexical_not_resolved(tmp_path: Path) -> None:
    """A junctioned ``.media`` must stay inside the space it belongs to.

    This is the real install's shape: ``<space>/.media`` is a junction to a store
    on another path. Resolving it would put every asset folder "outside" the
    space and silently reduce the catalog to ``docs`` + ``.lab``.
    """
    real = tmp_path / "store"
    (real / "branding").mkdir(parents=True)
    space = tmp_path / "space"
    space.mkdir()
    try:
        os.symlink(real, space / ".media", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform/user cannot create directory links")
    branding = [d for d in list_destinations(space, space="s") if d.kind == "branding"]
    assert branding, "a junctioned .media lost every asset folder"
    assert branding[0].relpath == ".media/branding"


# ── Classification ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("filename", "mime", "kind", "expected", "method"),
    [
        ("invoice.pdf", "application/pdf", "document", "docs", "rule"),
        ("clip.mp4", "video/mp4", "video", "videos", "rule"),
        ("note.m4a", "audio/mp4", "voice", "audio", "rule"),
        ("handoff.tsx", "text/plain", "document", "handoff", "rule"),
    ],
)
def test_deterministic_formats_are_filed_by_rule(
    space: Path, filename: str, mime: str, kind: str, expected: str, method: str
) -> None:
    proposal = T.classify(_ctx(filename=filename, mime=mime, kind=kind), _dests(space), use_llm=False)
    assert (proposal.kind, proposal.method) == (expected, method)
    assert proposal.confidence >= 0.9  # a rule is allowed to act alone


def test_a_zip_is_not_a_document_and_never_auto_files(space: Path) -> None:
    ctx = _ctx(filename="assets.zip", mime="application/zip", kind="document")
    assert ctx.media_class == "archive"
    proposal = T.classify(ctx, _dests(space), use_llm=False)
    assert proposal.method == "heuristic"


def test_logo_ranks_branding_above_images(space: Path) -> None:
    ctx = _ctx(caption="new brand logo, dark variant", description="monochrome wordmark on white")
    proposal = T.classify(ctx, _dests(space), use_llm=False)
    assert proposal.kind == "branding"
    assert proposal.method == "heuristic"  # a guess still asks


def test_midjourney_render_ranks_generated(space: Path) -> None:
    proposal = T.classify(_ctx(filename="midjourney_render_04.webp"), _dests(space), use_llm=False)
    assert proposal.kind == "generated"


def test_media_class_matrix() -> None:
    assert T.media_class("photo", "image/png") == "image"
    assert T.media_class("", "", ".mp4") == "video"
    assert T.media_class("voice", "audio/ogg") == "audio"
    assert T.media_class("", "", ".pdf") == "document"
    assert T.media_class("", "", ".tsx") == "code"
    assert T.media_class("", "application/zip", ".zip") == "archive"
    assert T.media_class("", "application/octet-stream", ".bin") == "other"


# ── The auto-file gate ──────────────────────────────────────


def test_rule_at_high_confidence_files_alone(space: Path) -> None:
    proposal = T.classify(_ctx(filename="invoice.pdf", mime="application/pdf"), _dests(space), use_llm=False)
    verdict = T.should_auto(proposal, T.TriageSettings(auto_file=True, min_confidence=0.85))
    assert verdict.auto is True


def test_heuristic_never_files_alone(space: Path) -> None:
    proposal = T.classify(_ctx(caption="some logo"), _dests(space), use_llm=False)
    verdict = T.should_auto(proposal, T.TriageSettings(auto_file=True, min_confidence=0.3))
    assert verdict.auto is False
    assert "proposes" in verdict.why


def test_an_llm_answer_proposes_but_never_files_alone() -> None:
    proposal = T.Proposal(kind="branding", confidence=0.99, method="llm", reason="looks like a wordmark")
    verdict = T.should_auto(proposal, T.TriageSettings(auto_file=True, min_confidence=0.5))
    assert verdict.auto is False
    assert "llm" in verdict.why


def test_keep_is_never_automatic() -> None:
    proposal = T.Proposal(kind=T.KEEP, confidence=1.0, method="llm")
    assert T.should_auto(proposal, T.TriageSettings()).auto is False


def test_a_close_runner_up_forces_a_question() -> None:
    proposal = T.Proposal(
        kind="branding", confidence=0.9, method="clef", alternatives=(("images", 0.85),)
    )
    verdict = T.should_auto(proposal, T.TriageSettings(margin=0.12))
    assert verdict.auto is False
    assert "runner-up" in verdict.why


def test_low_confidence_asks_with_a_sentence() -> None:
    proposal = T.Proposal(kind="docs", confidence=0.6, method="clef")
    verdict = T.should_auto(proposal, T.TriageSettings(min_confidence=0.85))
    assert verdict.auto is False
    assert "gate" in verdict.why


def test_per_space_override_can_disable_auto_file() -> None:
    proposal = T.Proposal(kind="docs", confidence=0.99, method="rule")
    verdict = T.should_auto(proposal, T.TriageSettings(auto_file=True), {"auto_file": False})
    assert verdict.auto is False


def test_per_space_override_can_raise_the_gate() -> None:
    proposal = T.Proposal(kind="docs", confidence=0.9, method="rule")
    verdict = T.should_auto(
        proposal, T.TriageSettings(min_confidence=0.5), {"min_confidence": 0.95}
    )
    assert verdict.auto is False


# ── Naming ──────────────────────────────────────────────────


def test_a_generic_telegram_name_becomes_kind_plus_slug(space: Path) -> None:
    dest = next(d for d in _dests(space) if d.kind == "images")
    ctx = _ctx(filename="file_0.jpg", caption="new brand logo dark")
    name = T.target_name(ctx, dest, now=1_760_000_000)
    assert re.match(r"^\d{8}_images-brand-logo-dark\.jpg$", name), name


def test_a_meaningful_name_is_kept_and_only_gains_the_date(space: Path) -> None:
    dest = next(d for d in _dests(space) if d.kind == "docs")
    name = T.target_name(_ctx(filename="invoice-2026.pdf"), dest, now=1_760_000_000)
    assert re.match(r"^\d{8}_invoice-2026\.pdf$", name), name


def test_an_already_dated_name_is_not_dated_twice(space: Path) -> None:
    dest = next(d for d in _dests(space) if d.kind == "docs")
    name = T.target_name(_ctx(filename="2026-10-01_report.pdf"), dest)
    assert name == "2026-10-01_report.pdf"


# ── Filing, provenance, undo ────────────────────────────────


def _file_one(space: Path, store: InboxStore, tmp_path: Path, *, name: str = "logo.png"):
    source = tmp_path / "incoming" / name
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"PNGDATA" * 100)
    ctx = _ctx(filename=name, source_path=str(source), size=source.stat().st_size, caption="brand logo")
    destinations = _dests(space)
    proposal = T.classify(ctx, destinations, use_llm=False)
    item = T.record_item(ctx, space="demo", proposal=proposal, store=store)
    destination = T.get_destination(destinations, "branding")
    result = T.file_item(ctx, destination, store=store, item_id=item.id or 0, proposal=proposal)
    return ctx, item, destination, result


def test_filing_copies_the_file_writes_provenance_and_records_it(
    space: Path, store: InboxStore, tmp_path: Path
) -> None:
    ctx, item, destination, result = _file_one(space, store, tmp_path)
    assert result.ok and result.path and result.path.is_file()
    assert result.path.parent == destination.path
    assert result.path.read_bytes() == b"PNGDATA" * 100
    # The source is copied, never moved: the catalog cache keeps its file.
    assert Path(ctx.source_path).is_file()

    side = json.loads((result.sidecar or Path("")).read_text(encoding="utf-8"))
    assert side["sha256"] == T.sha256_file(result.path)
    assert side["source"]["chat_id"] == ctx.chat_id
    assert side["source"]["message_id"] == ctx.message_id
    assert side["original_name"] == ctx.filename
    assert side["destination"] == ".media/branding"
    assert side["text"]["caption"] == "brand logo"

    row = store.get_triage(item.id or 0)
    assert row is not None and row.status == "filed"
    assert row.result_path == str(result.path)


def test_undo_removes_the_copy_and_the_sidecar_but_keeps_the_records(
    space: Path, store: InboxStore, tmp_path: Path
) -> None:
    _ctx_, item, _dest, result = _file_one(space, store, tmp_path)
    target = result.path
    sidecar = result.sidecar
    assert target and target.is_file() and sidecar and sidecar.is_file()

    report = T.undo_item(item.id or 0, store)
    assert report["ok"] is True
    assert not target.exists()
    assert not sidecar.exists()
    assert store.get_triage(item.id or 0).status == "undone"

    with pytest.raises(T.TriageError):
        T.undo_item(item.id or 0, store)


def test_undo_refuses_to_delete_a_file_that_changed(
    space: Path, store: InboxStore, tmp_path: Path
) -> None:
    _ctx_, item, _dest, result = _file_one(space, store, tmp_path)
    assert result.path is not None
    result.path.write_bytes(b"EDITED AFTER FILING")
    with pytest.raises(T.TriageError):
        T.undo_item(item.id or 0, store)
    assert result.path.is_file(), "undo deleted a file it had refused to touch"


def test_keep_records_without_touching_anything(space: Path, store: InboxStore, tmp_path: Path) -> None:
    ctx = _ctx(filename="meme.png", source_path=str(tmp_path / "nope.png"))
    item = T.record_item(ctx, space="demo", proposal=T.Proposal(kind="images"), store=store)
    kept = T.keep_item(item.id or 0, store)
    assert kept.status == "kept"
    assert not (tmp_path / "nope.png").exists()


# ── The card the gateway posts ──────────────────────────────


def test_every_callback_payload_fits_telegram_64_bytes(space: Path) -> None:
    destinations = _dests(space)
    proposal = T.Proposal(
        kind="branding", confidence=0.9, method="clef", alternatives=(("images", 0.4), ("docs", 0.1))
    )
    keyboards = [
        TT.card_keyboard(999_999, proposal, destinations),
        TT.picker_keyboard(999_999, destinations),
    ]
    for keyboard in keyboards:
        for row in keyboard["inline_keyboard"]:
            for button in row:
                payload = button["callback_data"]
                assert payload.startswith(TT.PREFIX)
                assert len(payload.encode("utf-8")) <= 64, payload


def test_callback_codes_resolve_to_real_destinations(space: Path) -> None:
    destinations = _dests(space)
    item = T.TriageItem(
        id=1,
        kind="branding",
        alternatives=json.dumps([["images", 0.4], ["docs", 0.1]]),
    )
    assert TT._kind_for_code("a", item, destinations) == "branding"
    assert TT._kind_for_code("b", item, destinations) == "images"
    assert TT._kind_for_code("c", item, destinations) == "docs"
    assert TT._kind_for_code("d0", item, destinations) == destinations[0].kind
    assert TT._kind_for_code("d999", item, destinations) is None
    assert TT._kind_for_code("nonsense", item, destinations) is None


def test_the_card_says_where_and_how_sure(space: Path) -> None:
    destinations = _dests(space)
    ctx = _ctx(filename="logo.png", caption="brand logo")
    proposal = T.Proposal(kind="branding", confidence=0.94, method="clef", reason="vector wordmark")
    text = TT.card_text(ctx, proposal, destinations, T.AutoDecision(True, "94% sure"), space="demo")
    assert "branding" in text
    assert "94%" in text
    assert "vector wordmark" in text


def test_the_card_survives_a_restart_from_the_row_alone(
    space: Path, store: InboxStore, tmp_path: Path
) -> None:
    """A press three days later has no payload — the row must rebuild the card."""
    source = tmp_path / "incoming" / "file_0.png"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"x")
    ctx = _ctx(
        source_path=str(source),
        caption="dark brand logo",
        description="wordmark on white",
        forward_from="@design_gems",
        size=321,
    )
    item = T.record_item(ctx, space="demo", proposal=T.Proposal(kind="branding", method="clef"), store=store)
    rebuilt = TT._ctx_of(store.get_triage(item.id or 0))
    assert rebuilt.caption == "dark brand logo"
    assert rebuilt.description == "wordmark on white"
    assert rebuilt.forward_from == "@design_gems"
    assert rebuilt.size == 321
    assert rebuilt.source_path == str(source)
    assert rebuilt.media_class == "image"


# ── The extension gate ─────────────────────────────────────


def test_ib_prefix_belongs_to_the_inbox_extension_and_passes_its_gate(space: Path) -> None:
    assert tx.extension_for_callback("ib:12:a") == "inbox"
    assert tx.callback_enabled("ib:12:a") is True
    keyboard = TT.card_keyboard(12, T.Proposal(kind="branding"), _dests(space))
    assert tx.filter_keyboard(keyboard) == keyboard


def test_the_inbox_extension_is_switchable_and_off_by_default_false() -> None:
    ext = tx.get("inbox")
    assert ext is not None
    assert ext.callback_prefixes == ("ib:",)
    assert ext.locked is False
    assert "ib:" in {prefix for e in tx.EXTENSIONS for prefix in e.callback_prefixes}


# ── Caption tags decide before the model ────────────────────


def test_a_folder_tag_files_without_any_model(space: Path) -> None:
    destinations = _dests(space)
    ctx = _ctx(caption="#inbox #branding")
    intent = T.resolve_tag_intent(ctx.caption)
    proposal, verdict = T.decide_with_intent(ctx, T.TriageSettings(), destinations, {}, intent)
    assert (proposal.kind, proposal.method) == ("branding", "tag")
    assert verdict.auto is True


def test_logo_alias_points_at_branding(space: Path) -> None:
    destinations = _dests(space)
    ctx = _ctx(caption="#logo")
    intent = T.resolve_tag_intent(ctx.caption)
    proposal, _verdict = T.decide_with_intent(ctx, T.TriageSettings(), destinations, {}, intent)
    assert (proposal.kind, proposal.method) == ("branding", "tag")


def test_two_folder_tags_ask_instead_of_picking(space: Path) -> None:
    destinations = _dests(space)
    ctx = _ctx(caption="#branding #docs")
    intent = T.resolve_tag_intent(ctx.caption)
    _proposal, verdict = T.decide_with_intent(ctx, T.TriageSettings(), destinations, {}, intent)
    assert verdict.auto is False
    assert "disagree" in verdict.why


def test_two_space_tags_ask_and_never_auto_file(space: Path) -> None:
    from navig.inbox.tag_intent import resolve_intent

    destinations = _dests(space)

    def lookup(tag: str):
        return (tag, space) if tag in {"grabnite", "navig"} else None

    ctx = _ctx(caption="#grabnite #navig #branding")
    intent = resolve_intent(ctx.caption, space_lookup=lookup)
    proposal, verdict = T.decide_with_intent(ctx, T.TriageSettings(), destinations, {}, intent)
    assert intent.space_conflict is True
    assert verdict.auto is False
    assert "disagree" in verdict.why
    assert proposal.kind  # still a usable proposal for the card's buttons


def test_content_hashtags_fall_through_to_the_classifier(space: Path) -> None:
    destinations = _dests(space)
    ctx = _ctx(filename="invoice.pdf", kind="document", mime="application/pdf", caption="#design #weekend")
    intent = T.resolve_tag_intent(ctx.caption)
    assert intent.explicit is False
    proposal, _verdict = T.decide_with_intent(ctx, T.TriageSettings(), destinations, {}, intent)
    assert proposal.method == "rule"  # the file's own format still decides


def test_a_filename_slug_ignores_caption_tags(space: Path) -> None:
    dest = next(d for d in _dests(space) if d.kind == "images")
    ctx = _ctx(filename="file_0.jpg", caption="#inbox #grabnite new checkout screen")
    name = T.target_name(ctx, dest, now=1_760_000_000)
    assert "grabnite" not in name and "inbox" not in name
    assert "checkout" in name


def test_a_space_tag_files_into_the_tagged_space(space: Path, store: InboxStore, tmp_path: Path, monkeypatch) -> None:
    from navig.inbox.tag_intent import TagIntent

    other = tmp_path / "other-space"
    for rel in (".navig", ".media/branding", ".lab", "docs"):
        (other / rel).mkdir(parents=True)
    source = tmp_path / "incoming" / "logo.png"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"PNGDATA")
    ctx = _ctx(filename="logo.png", source_path=str(source), caption="#inbox #other #branding")

    monkeypatch.setattr(TT, "InboxStore", lambda: store)
    monkeypatch.setattr(
        TT.core,
        "resolve_tag_intent",
        lambda caption: TagIntent(
            tags=("inbox", "other", "branding"),
            marker=True,
            space=("other", other),
            spaces=(("other", other),),
            kind_tags=("branding",),
        ),
    )
    outcome = TT._plan(ctx, T.TriageSettings(enabled=True, auto_file=True))
    assert outcome.space == "other"
    assert outcome.filed is not None and outcome.filed.ok
    assert outcome.filed.path is not None
    assert outcome.filed.path.parent == other / ".media" / "branding"


def test_a_folder_tag_files_into_the_default_space(space: Path, store: InboxStore, tmp_path: Path, monkeypatch) -> None:
    from navig.inbox.tag_intent import TagIntent

    source = tmp_path / "incoming" / "file_0.png"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"PNGDATA")
    ctx = _ctx(filename="file_0.png", source_path=str(source), caption="#branding")

    monkeypatch.setattr(TT, "InboxStore", lambda: store)
    monkeypatch.setattr(TT.core, "resolve_space_target", lambda name=None: ("demo", space))
    monkeypatch.setattr(
        TT.core,
        "resolve_tag_intent",
        lambda caption: TagIntent(tags=("branding",), kind_tags=("branding",)),
    )
    outcome = TT._plan(ctx, T.TriageSettings(enabled=True, auto_file=True))
    assert outcome.space == "demo"
    assert outcome.filed is not None and outcome.filed.ok
    assert outcome.filed.path is not None
    assert outcome.filed.path.parent.name == "branding"


# ── The tap handler, end to end (fake channel) ─────────────


class _FakeChannel:
    """Just enough of TelegramChannel for one press: records what was called."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def _api_call(self, method: str, data: dict | None = None, **_kw):
        self.calls.append((method, dict(data or {})))
        if method == "sendMessage":
            return {"message_id": 77}
        return {"ok": True}

    def called(self, method: str) -> list[dict]:
        return [data for name, data in self.calls if name == method]


@pytest.fixture
def wired(space: Path, store: InboxStore, tmp_path: Path, monkeypatch):
    """Point the module at a fixture space + store, and hand back a ready item."""
    source = tmp_path / "incoming" / "logo.png"
    source.parent.mkdir(exist_ok=True)
    source.write_bytes(b"PNGDATA")
    ctx = _ctx(filename="logo.png", source_path=str(source), size=8, caption="brand logo")

    monkeypatch.setattr(TT.core, "resolve_space_target", lambda name=None: ("demo", space))
    monkeypatch.setattr(TT.core, "settings_from_config", lambda: T.TriageSettings(enabled=True))
    monkeypatch.setattr(TT, "InboxStore", lambda: store)

    proposal = T.Proposal(kind="branding", confidence=0.9, method="clef", reason="wordmark")
    item = T.record_item(ctx, space="demo", proposal=proposal, store=store)
    channel = _FakeChannel()
    callback = {
        "id": "cq1",
        "message": {"chat": {"id": 5}, "message_id": 77},
    }
    return channel, item, callback


@pytest.mark.asyncio
async def test_accepting_a_card_files_it_and_edits_the_card_into_a_receipt(wired) -> None:
    channel, item, callback = wired
    await TT.handle_callback(channel, callback, f"ib:{item.id}:a")

    row = TT.InboxStore().get_triage(item.id or 0)
    assert row is not None and row.status == "filed"
    filed = Path(row.result_path or "")
    assert filed.is_file()
    assert filed.parent.name == "branding"

    edits = channel.called("editMessageText")
    assert edits and "Filed" in edits[0]["text"]
    assert channel.called("answerCallbackQuery")


@pytest.mark.asyncio
async def test_choosing_the_keep_button_files_nothing(wired) -> None:
    channel, item, callback = wired
    await TT.handle_callback(channel, callback, f"ib:{item.id}:k")
    row = TT.InboxStore().get_triage(item.id or 0)
    assert row is not None and row.status == "kept"
    assert row.result_path is None


@pytest.mark.asyncio
async def test_a_second_tap_says_already_instead_of_filing_twice(wired) -> None:
    channel, item, callback = wired
    await TT.handle_callback(channel, callback, f"ib:{item.id}:a")
    first = channel.called("answerCallbackQuery")[0]["text"]
    await TT.handle_callback(channel, callback, f"ib:{item.id}:a")
    answers = [call["text"] for call in channel.called("answerCallbackQuery")]
    assert "Filed to" in first
    assert "Already filed" in answers[-1]


@pytest.mark.asyncio
async def test_undo_button_removes_the_copy(wired) -> None:
    channel, item, callback = wired
    await TT.handle_callback(channel, callback, f"ib:{item.id}:a")
    filed = Path(TT.InboxStore().get_triage(item.id or 0).result_path or "")
    assert filed.is_file()
    await TT.handle_callback(channel, callback, f"ib:{item.id}:u")
    assert not filed.exists()
    assert TT.InboxStore().get_triage(item.id or 0).status == "undone"


@pytest.mark.asyncio
async def test_switched_off_extension_answers_instead_of_filing(wired, monkeypatch) -> None:
    channel, item, callback = wired
    monkeypatch.setattr(
        TT.core, "settings_from_config", lambda: T.TriageSettings(enabled=False)
    )
    await TT.handle_callback(channel, callback, f"ib:{item.id}:a")
    assert channel.called("answerCallbackQuery")[0]["text"] == "Inbox triage is switched off."
    assert TT.InboxStore().get_triage(item.id or 0).status == "pending"
