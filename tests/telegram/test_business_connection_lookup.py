"""Deck posts into a business room: the master switch and the post-restart lookup."""

from __future__ import annotations

import pytest

from navig.store.telegram_catalog import TelegramCatalogStore
from navig.telegram import business


@pytest.fixture
def store(tmp_path, monkeypatch):
    catalog = TelegramCatalogStore(db_path=tmp_path / "catalog.db")
    monkeypatch.setattr(business, "_store", lambda: catalog)
    monkeypatch.setattr(business, "_CHAT_BCID", {})
    monkeypatch.setattr(business.permissions, "business_enabled", lambda: True)
    monkeypatch.setattr(business, "connection_owner", lambda c: 1 if c == "conn1" else None)
    return catalog


def _message(store, chat_id, message_id, connection_id):
    store.upsert_message(chat_id, message_id, text="hi", kind="business",
                         raw={"business": True, "connection_id": connection_id})


def test_the_connection_is_recovered_from_the_catalog_after_a_restart(store):
    _message(store, 5, 1, "conn1")
    assert business.bcid_for_chat(5) == "conn1"
    assert business.bcid_for_chat(404) is None


def test_a_disconnected_connection_is_not_recovered(store):
    _message(store, 6, 1, "gone")
    assert business.bcid_for_chat(6) is None


def test_the_master_switch_covers_outbound_posts(store, monkeypatch):
    business._CHAT_BCID[5] = "conn1"
    _message(store, 5, 1, "conn1")
    monkeypatch.setattr(business.permissions, "business_enabled", lambda: False)
    assert business.bcid_for_chat(5) is None
