"""Catalog additions the user-account watcher needs.

``tg_peer_signals`` is the block-evidence ledger and the message lookups below are
what a live ``MessageDeleted`` update needs to find its chat. Both are additive: an
existing install gains the table on next open, without a schema-version bump, and
the business catcher's own columns are untouched.
"""

from __future__ import annotations

import pytest

from navig.store.telegram_catalog import TelegramCatalogStore


@pytest.fixture
def store(tmp_path):
    return TelegramCatalogStore(db_path=tmp_path / "catalog.db")


def test_schema_still_reports_the_committed_version(store):
    assert store.SCHEMA_VERSION == 1


def test_repeating_a_signal_keeps_the_first_seen_and_counts_it(store):
    store.record_signal(5, "last_seen_gone", detail="gone", at="2026-11-01T10:00:00+00:00")
    store.record_signal(5, "last_seen_gone", detail="gone", at="2026-11-06T10:00:00+00:00")
    rows = store.list_signals(chat_id=5)
    assert len(rows) == 1
    assert rows[0]["seen_count"] == 2
    assert rows[0]["first_seen"] == "2026-11-01T10:00:00+00:00"
    assert rows[0]["last_seen"] == "2026-11-06T10:00:00+00:00"


def test_signals_carry_the_chat_title(store):
    store.upsert_room(5, type="user", title="Ada")
    store.record_signal(5, "read_receipts_restricted")
    assert store.list_signals(chat_id=5)[0]["room_title"] == "Ada"


def test_signals_are_listed_newest_first(store):
    store.record_signal(5, "last_seen_gone", at="2026-11-01T10:00:00+00:00")
    store.record_signal(6, "last_seen_gone", at="2026-11-05T10:00:00+00:00")
    assert [r["chat_id"] for r in store.list_signals()] == [6, 5]


def test_forgetting_one_chat_leaves_the_others(store):
    store.record_signal(5, "last_seen_gone")
    store.record_signal(5, "read_receipts_restricted")
    store.record_signal(6, "last_seen_gone")
    assert store.clear_signals(5) == 2
    assert [r["chat_id"] for r in store.list_signals()] == [6]
    assert store.clear_signals() == 1
    assert store.list_signals() == []


def test_a_deleted_message_names_its_chat(store):
    for chat_id in (5, 6):
        store.upsert_room(chat_id, type="user", title=str(chat_id))
        store.upsert_message(chat_id, 42, text="same id in two chats", kind="text")
    assert store.chats_for_message(42) == [5, 6]
    store.mark_message_deleted(5, 42)
    assert store.chats_for_message(42) == [6]


def test_live_refs_are_the_rows_a_sweep_can_ask_about(store):
    store.upsert_room(5, type="user", title="Ada")
    store.upsert_message(5, 1, text="kept", kind="text", date="2026-01-01T00:00:00+00:00")
    store.upsert_message(5, 2, text="gone", kind="text", date="2026-01-02T00:00:00+00:00")
    store.mark_message_deleted(5, 2)
    refs = store.live_refs(5)
    assert [r["message_id"] for r in refs] == [1]
    assert refs[0]["date"] == "2026-01-01T00:00:00+00:00"


def test_live_refs_respect_the_limit(store):
    store.upsert_room(5, type="user", title="Ada")
    for mid in range(1, 6):
        store.upsert_message(5, mid, text=f"m{mid}", kind="text")
    assert len(store.live_refs(5, limit=3)) == 3
