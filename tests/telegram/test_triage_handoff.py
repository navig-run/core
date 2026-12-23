"""The catalog → triage hand-off: who may have a file filed, and how often."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.inbox import triage as core
from navig.telegram import telegram_triage as tt

OWNER = 4242


class _Catalog:
    def __init__(self, sender_id: int) -> None:
        self.sender_id = sender_id

    def get_media(self, media_id):
        return {"id": media_id, "chat_id": self.sender_id, "message_id": 5, "local_path": "x.pdf"}

    def get_message_by_ref(self, chat_id, message_id):
        return {"sender_id": self.sender_id}

    def get_message_payload(self, chat_id, message_id):
        return {}


class _Channel:
    def _is_user_authorized(self, user_id, chat_id, is_group):
        return user_id == OWNER


@pytest.fixture
def handoff(monkeypatch):
    from navig.gateway.channels import telegram_extensions
    from navig.store import telegram_catalog

    state = SimpleNamespace(planned=[], inbox_on=True, seen=None, sender=OWNER)
    monkeypatch.setattr(core, "settings_from_config", lambda: core.TriageSettings(enabled=True))
    monkeypatch.setattr(telegram_extensions, "is_enabled", lambda ext: state.inbox_on)
    monkeypatch.setattr(telegram_catalog, "get_telegram_catalog", lambda: _Catalog(state.sender))
    monkeypatch.setattr(
        tt, "InboxStore", lambda: SimpleNamespace(triage_for_media=lambda _id: state.seen)
    )
    monkeypatch.setattr(core, "context_from_media", lambda media, payload: SimpleNamespace(
        media_class="image", ocr="", transcript="", description="", source_path=""))

    def _plan(ctx, settings):
        state.planned.append(ctx)
        raise RuntimeError("stop after planning was reached")

    monkeypatch.setattr(tt, "_plan", _plan)
    return state


async def test_the_owner_s_media_is_triaged(handoff):
    await tt.on_media_ready(_Channel(), 1)
    assert len(handoff.planned) == 1


async def test_an_unauthorised_sender_files_nothing(handoff):
    handoff.sender = 999
    await tt.on_media_ready(_Channel(), 1)
    assert handoff.planned == []


async def test_the_inbox_extension_switch_stops_filing(handoff):
    handoff.inbox_on = False
    await tt.on_media_ready(_Channel(), 1)
    assert handoff.planned == []


async def test_reanalysis_does_not_file_twice(handoff):
    handoff.seen = object()
    await tt.on_media_ready(_Channel(), 1)
    assert handoff.planned == []


def test_runner_up_buttons_use_codes_the_callback_reads():
    dests = [SimpleNamespace(kind=k) for k in ("docs", "photos", "music")]
    proposal = core.Proposal(kind="docs", alternatives=(("gone", 0.4), ("music", 0.3), ("photos", 0.2)))
    item = SimpleNamespace(kind="docs", alternatives="[]")
    rows = tt.card_keyboard(7, proposal, dests)["inline_keyboard"]
    codes = [r[0]["callback_data"].split(":")[2] for r in rows[1:3]]
    assert [tt._kind_for_code(c, item, dests) for c in codes] == ["music", "photos"]


def test_the_store_finds_a_row_by_media(tmp_path):
    from navig.inbox.store import InboxStore, TriageItem

    store = InboxStore(tmp_path / "inbox.db")
    assert store.triage_for_media(3) is None
    store.insert_triage(TriageItem(media_id=3, chat_id=1))
    assert store.triage_for_media(3).media_id == 3
