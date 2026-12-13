"""Who blocked you: evidence and confidence, never a verdict.

MTProto does not expose "this peer blocked me": ``userFull.blocked`` means YOU
blocked THEM and ``updatePeerBlocked`` only reports your own blocklist. Everything
visible instead is ambiguous by construction — the "last seen: a long time ago"
bucket and refused read receipts are exactly what a privacy setting produces. So
this module records observations and scores them, and these tests pin the honesty
of that score: two fresh positive signals are "likely", a counter-signal cancels,
and stale evidence is not current.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import navig.telegram.blocked as blk
from navig.store.telegram_catalog import TelegramCatalogStore

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    return TelegramCatalogStore(db_path=tmp_path / "catalog.db")


def _room(store, chat_id=5, title="Ada"):
    store.upsert_room(chat_id, type="user", title=title)


class _Entity:
    def __init__(self, deleted=False):
        self.deleted = deleted
        self.id = 5
        self.first_name = "Ada"


class _Client:
    def __init__(self, entity=None, reads="restricted"):
        self._entity = entity
        self.reads = reads
        self.calls = 0

    async def get_entity(self, peer):
        if self._entity is None:
            raise ValueError("gone")
        return self._entity

    async def iter_messages(self, entity, limit=None):
        class _Msg:
            out = True
            id = 42
        yield _Msg()

    async def __call__(self, request):
        self.calls += 1
        if self.reads == "restricted":
            from telethon.errors import UserPrivacyRestrictedError

            class _Restricted(UserPrivacyRestrictedError):
                def __init__(self) -> None:
                    pass

            raise _Restricted
        return type("R", (), {"date": datetime(2026, 11, 1, tzinfo=timezone.utc)})()


# ── The score ────────────────────────────────────────────────────────────────


def test_no_signal_is_not_a_verdict():
    assert blk.confidence([]) == ("n/a", 0)


def test_one_positive_signal_is_only_possible():
    assert blk.confidence([blk.SIGNAL_LAST_SEEN_GONE]) == ("possible", 2)


def test_two_independent_signals_are_likely():
    label, score = blk.confidence([blk.SIGNAL_LAST_SEEN_GONE, blk.SIGNAL_READS_RESTRICTED])
    assert label == "likely"
    assert score == 4


def test_a_counter_signal_cancels_a_positive_one():
    label, score = blk.confidence([blk.SIGNAL_LAST_SEEN_GONE, blk.SIGNAL_LAST_SEEN_OK])
    assert (label, score) == ("not supported", 0)


def test_excluded_signals_end_the_question():
    assert blk.confidence([blk.SIGNAL_UNRESOLVABLE]) == ("n/a", 0)
    assert blk.confidence([blk.SIGNAL_ACCOUNT_DELETED, blk.SIGNAL_LAST_SEEN_GONE]) == (
        "possible", 2)


def test_stale_evidence_is_not_current():
    old = (NOW - timedelta(days=blk.FRESH_DAYS + 1)).isoformat()
    label, score = blk.confidence(
        [blk.SIGNAL_LAST_SEEN_GONE, blk.SIGNAL_READS_RESTRICTED],
        now=NOW, freshness={blk.SIGNAL_LAST_SEEN_GONE: old,
                            blk.SIGNAL_READS_RESTRICTED: old})
    assert (label, score) == ("not supported", 0)


def test_fresh_evidence_within_the_window_still_count():
    fresh = (NOW - timedelta(days=1)).isoformat()
    label, _ = blk.confidence(
        [blk.SIGNAL_LAST_SEEN_GONE, blk.SIGNAL_READS_RESTRICTED],
        now=NOW, freshness={blk.SIGNAL_LAST_SEEN_GONE: fresh,
                            blk.SIGNAL_READS_RESTRICTED: fresh})
    assert label == "likely"


def test_basis_names_the_observations_not_the_score():
    text = blk.basis([blk.SIGNAL_LAST_SEEN_GONE, blk.SIGNAL_READS_RESTRICTED])
    assert "last-seen" in text
    assert "read times" in text


# ── One peer ─────────────────────────────────────────────────────────────────


async def test_scan_records_both_signals_and_scores_them(store, monkeypatch):
    _room(store)
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "gone")
    row = await blk.scan_chat(_Client(_Entity()), store, 5, now=NOW)
    assert set(row["signals"]) == {blk.SIGNAL_LAST_SEEN_GONE, blk.SIGNAL_READS_RESTRICTED}
    assert row["confidence"] == "likely"
    assert store.list_signals(chat_id=5)


async def test_visible_reads_and_a_status_are_counter_evidence(store, monkeypatch):
    _room(store)
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "recently")
    row = await blk.scan_chat(_Client(_Entity(), reads="ok"), store, 5, now=NOW)
    assert row["confidence"] == "not supported"
    assert {s["signal"] for s in store.list_signals(chat_id=5)} == {
        blk.SIGNAL_LAST_SEEN_OK, blk.SIGNAL_READS_OK}


async def test_an_unresolvable_chat_is_not_a_block(store):
    _room(store)
    row = await blk.scan_chat(_Client(None), store, 5, now=NOW)
    assert row["signals"] == [blk.SIGNAL_UNRESOLVABLE]
    assert row["confidence"] == "n/a"


async def test_a_deleted_account_is_not_a_block(store):
    _room(store)
    row = await blk.scan_chat(_Client(_Entity(deleted=True)), store, 5, now=NOW)
    assert row["signals"] == [blk.SIGNAL_ACCOUNT_DELETED]
    assert row["confidence"] == "n/a"


# ── The ledger ───────────────────────────────────────────────────────────────


async def test_the_ledger_scores_what_the_scan_stored(store, monkeypatch):
    _room(store)
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "gone")
    await blk.scan_chat(_Client(_Entity()), store, 5, now=NOW)
    rows = blk.ledger(store, now=NOW)
    assert len(rows) == 1
    assert rows[0]["title"] == "Ada"
    assert rows[0]["confidence"] == "likely"
    assert rows[0]["stale"] is False
    assert "last-seen" in rows[0]["basis"]


async def test_an_old_observation_is_reported_as_stale(store, monkeypatch):
    _room(store)
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "recently")
    await blk.scan_chat(_Client(_Entity(), reads="ok"), store, 5,
                        now=NOW - timedelta(days=blk.FRESH_DAYS + 5))
    rows = blk.ledger(store, now=NOW)
    assert rows[0]["stale"] is True


async def test_forget_clears_one_peer_or_all(store, monkeypatch):
    _room(store, 5, "Ada")
    _room(store, 6, "Grace")
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "gone")
    await blk.scan_chat(_Client(_Entity()), store, 5, now=NOW)
    await blk.scan_chat(_Client(_Entity()), store, 6, now=NOW)
    assert blk.forget(store, 5) >= 1
    assert [r["chat_id"] for r in blk.ledger(store, now=NOW)] == [6]
    assert blk.forget(store) >= 1
    assert blk.ledger(store, now=NOW) == []


async def test_scan_classifies_and_keeps_errors(store, monkeypatch):
    _room(store, 5, "Ada")
    _room(store, 6, "Grace")
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "gone")

    class _Partial(_Client):
        async def get_entity(self, peer):
            if abs(int(peer)) == 6:
                raise ValueError("gone")
            return self._entity

    report = await blk.scan(_Partial(_Entity()), store, now=NOW)
    assert report["checked"] == 2
    assert report["with_evidence"] == 1
    assert report["rows"][0]["chat_id"] == 5


# ── Which peers the scan walks ───────────────────────────────────────────────


def _user(uid: int, first: str, *, bot: bool = False, deleted: bool = False, is_self: bool = False):
    from telethon.tl.types import User

    return User(
        id=uid,
        first_name=first,
        bot=bot,
        deleted=deleted,
        is_self=is_self,
    )


class _Dialog:
    def __init__(self, entity):
        self.entity = entity


class _DialogClient(_Client):
    def __init__(self, dialogs):
        super().__init__(_Entity())
        self.dialogs = dialogs

    def iter_dialogs(self, limit=None):
        async def _gen():
            for dialog in self.dialogs:
                yield dialog

        return _gen()


async def test_the_dialog_walk_skips_bots_self_and_deleted_accounts(store):
    dialogs = [
        _Dialog(_user(11, "Ada")),
        _Dialog(_user(12, "Helper", bot=True)),
        _Dialog(_user(13, "Me", is_self=True)),
        _Dialog(_user(14, "Gone", deleted=True)),
        _Dialog(object()),
        _Dialog(_user(15, "Grace")),
    ]
    targets = await blk._dialog_targets(_DialogClient(dialogs), store, limit=10)
    assert [chat_id for chat_id, _ in targets] == [11, 15]
    assert store.get_room(11)["title"] == "Ada"


async def test_scan_reads_the_dialogs_when_asked(store, monkeypatch):
    monkeypatch.setattr("navig.telegram.contacts.status_bucket", lambda user: "gone")
    client = _DialogClient([_Dialog(_user(11, "Ada"))])
    report = await blk.scan(client, store, from_dialogs=True, now=NOW)
    assert report["checked"] == 1
    assert report["with_evidence"] == 1
    assert store.list_signals(chat_id=11)
