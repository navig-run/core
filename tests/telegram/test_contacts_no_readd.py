"""Someone filed once and since removed is never added again — unless asked.

The owner's rule (2026-11-29): people from the DAVI / MINSK DAVI / MTP cohorts who
were filed and then left the contact list — deleted by hand, blocked-and-deleted,
an add that never stuck — must not come back on the next run. Measured that day:
414 of 1,280 filed people were no longer contacts, and both add paths (`contacts
tag` for groups, `contacts tag-list` for handle lists) would have planned every one
of them as a fresh add, because "not a contact" was the only test.

No test reaches Telegram: the journal is a temp file and the client is a fake.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from telethon.tl.functions.contacts import GetContactsRequest

from navig.telegram import contacts as tgc


def _w(uid, handle, *, kind="write", action="add", tag="DAVI"):
    return {"kind": kind, "action": action, "user_id": uid, "handle": handle,
            "username": handle, "tag": tag, "chat": "t", "at": "2026-09-01"}


# ── the rule ─────────────────────────────────────────────────────────────────


def test_filed_then_gone_is_removed_and_still_present_is_not():
    ids, handles = tgc.removed_after_filing([_w(1, "Gone"), _w(2, "Here")], present_ids={2})
    assert ids == {1}
    assert handles == {"gone"}, "handles compare case-insensitively"


def test_a_pruned_or_undone_person_counts_as_removed():
    recs = [{"kind": "prune", "user_id": 3, "username": "pruned"},
            {"kind": "undo", "action": "add", "user_id": 4}]
    assert tgc.removed_after_filing(recs, present_ids=set())[0] == {3, 4}


def test_records_that_are_not_filings_are_ignored():
    assert tgc.removed_after_filing([{"kind": "note", "user_id": 5}], set()) == (set(), set())


# ── group runs (MTP): plan_tagging ───────────────────────────────────────────


def _member(uid, name="x"):
    return {"user_id": uid, "username": name, "first_name": name, "last_name": None}


def test_a_removed_member_is_never_planned_as_an_add():
    plan = tgc.plan_tagging([_member(1), _member(2)], {}, me_id=0, tag="MTP",
                            removed_ids={1})
    by = {r["user_id"]: r["action"] for r in plan}
    assert by == {1: "previously-removed", 2: "add"}


def test_without_the_set_the_old_behaviour_is_unchanged():
    """`include_removed=True` passes an empty set: everyone missing is an add again."""
    plan = tgc.plan_tagging([_member(1)], {}, me_id=0, tag="MTP", removed_ids=set())
    assert plan[0]["action"] == "add"


def test_previously_removed_is_a_declared_action():
    assert "previously-removed" in tgc.ACTIONS


# ── handle lists (DAVI / MINSK DAVI): tag_handles ────────────────────────────


class User(SimpleNamespace):
    """Named `User` because taggable_reason() checks the entity's class name."""


class _Client:
    def __init__(self, present=(), entities=None):
        self.present = list(present)
        self.entities = entities or {}
        self.lookups: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __call__(self, req):
        if isinstance(req, GetContactsRequest):
            return SimpleNamespace(users=self.present)
        raise AssertionError(f"a dry run must send nothing else: {req!r}")

    async def get_entity(self, handle):
        self.lookups.append(handle)
        return self.entities[handle]


def _run(monkeypatch, tmp_path, records, client, entries, **kw):
    p = tmp_path / "runs.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    monkeypatch.setattr(tgc, "journal_path", lambda: p)
    monkeypatch.setattr(tgc, "UserClient", lambda: client)
    return asyncio.run(tgc.tag_handles(entries, tag="DAVI", resolve_delay=0, **kw))


def test_a_removed_handle_is_skipped_before_its_lookup(monkeypatch, tmp_path):
    """No lookup is spent on someone the journal already knows is gone."""
    client = _Client(entities={"fresh": User(id=9, first_name="F", last_name=None)})
    res = _run(monkeypatch, tmp_path, [_w(1, "Gone")], client,
               [{"handle": "@gone"}, {"handle": "fresh"}])
    assert [r["handle"] for r in res["previously_removed"]] == ["gone"]
    assert [r["handle"] for r in res["todo"]] == ["fresh"]
    assert client.lookups == ["fresh"], "the removed handle cost no lookup"


def test_a_renamed_removed_person_is_caught_by_id(monkeypatch, tmp_path):
    """They changed their username after being filed: the id still matches."""
    client = _Client(entities={"newname": User(id=1, first_name="G", last_name=None)})
    res = _run(monkeypatch, tmp_path, [_w(1, "oldname")], client, [{"handle": "newname"}])
    assert res["todo"] == []
    assert res["previously_removed"] == [{"handle": "newname", "user_id": 1, "matched": "user_id"}]


def test_minsk_davi_entries_are_covered_too(monkeypatch, tmp_path):
    """A MINSK DAVI line is a DAVI line with a city surname: same skip."""
    client = _Client()
    res = _run(monkeypatch, tmp_path, [_w(1, "minsker")], client,
               [{"handle": "minsker", "last_name": "MINSK"}])
    assert res["todo"] == [] and len(res["previously_removed"]) == 1


def test_include_removed_is_the_explicit_way_back(monkeypatch, tmp_path):
    client = _Client(entities={"gone": User(id=1, first_name="G", last_name=None)})
    res = _run(monkeypatch, tmp_path, [_w(1, "gone")], client, [{"handle": "gone"}],
               include_removed=True)
    assert [r["handle"] for r in res["todo"]] == ["gone"]
    assert res["previously_removed"] == []


def test_someone_still_in_the_list_is_not_treated_as_removed(monkeypatch, tmp_path):
    present = User(id=1, first_name="Kept", last_name="DAVI", username="kept")
    client = _Client(present=[present], entities={"kept": present})
    res = _run(monkeypatch, tmp_path, [_w(1, "kept")], client, [{"handle": "kept"}])
    assert res["previously_removed"] == []


# ── explicit exclusions: people the journal never filed ──────────────────────
#
# 2026-11-30: six russians_in_montpellier members were contacts on 24 Aug, were never
# written by the tool, and are gone now — added and removed by hand, so the journal
# cannot know them. `contacts exclude` records them; the same guard then skips them.


def _journal_at(monkeypatch, tmp_path, records=()):
    p = tmp_path / "runs.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    monkeypatch.setattr(tgc, "journal_path", lambda: p)
    return p


def test_an_excluded_id_is_removed_unless_present(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"user_id": 7, "handle": "byhand"}], reason="hand-added, removed")
    ids, handles = tgc.removed_after_filing(tgc.read_journal(), present_ids=set())
    assert ids == {7} and handles == {"byhand"}
    assert tgc.removed_after_filing(tgc.read_journal(), present_ids={7})[0] == set()


def test_a_handle_only_exclusion_is_honoured(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"handle": "@NoId"}])
    assert tgc.removed_after_filing(tgc.read_journal(), set()) == (set(), {"noid"})


def test_excluding_twice_records_once(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"user_id": 7}])
    res = tgc.exclude_contacts([{"user_id": 7}, {"handle": ""}])
    assert res["added"] == []
    assert [s["why"] for s in res["skipped"]] == ["already excluded", "no user_id or handle"]
    assert sum(r.get("kind") == "exclude" for r in tgc.read_journal()) == 1


def test_a_group_plan_skips_an_excluded_member(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"user_id": 1}])
    removed, _ = tgc.removed_after_filing(tgc.read_journal(), set())
    plan = tgc.plan_tagging([_member(1), _member(2)], {}, me_id=0, tag="MTP", removed_ids=removed)
    assert {r["user_id"]: r["action"] for r in plan} == {1: "previously-removed", 2: "add"}


def test_a_handle_list_skips_an_excluded_handle_without_a_lookup(monkeypatch, tmp_path):
    p = _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"handle": "byhand"}])
    client = _Client()
    monkeypatch.setattr(tgc, "UserClient", lambda: client)
    res = asyncio.run(tgc.tag_handles([{"handle": "byhand"}], tag="MTP", resolve_delay=0))
    assert res["todo"] == [] and client.lookups == []
    assert p.exists()


# ── the journal is backed up, and survives losing the live file ──────────────


def test_every_exclusion_leaves_a_dated_backup(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"user_id": 1}])
    copies = list(tgc.journal_backup_dir().glob("contact_runs-*.jsonl"))
    assert len(copies) == 1
    assert "exclude" in copies[0].read_text(encoding="utf-8")


def test_only_the_newest_backups_are_kept(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path, [_w(1, "a")])
    monkeypatch.setattr(tgc, "JOURNAL_BACKUPS_KEPT", 3)
    for _ in range(5):
        tgc.backup_journal()
    assert len(list(tgc.journal_backup_dir().glob("contact_runs-*.jsonl"))) == 3


def test_a_lost_journal_is_read_from_its_newest_backup(monkeypatch, tmp_path):
    """The guard must not forget everyone because one file was deleted."""
    p = _journal_at(monkeypatch, tmp_path, [_w(1, "gone")])
    tgc.backup_journal()
    p.unlink()
    ids, handles = tgc.removed_after_filing(tgc.read_journal(), set())
    assert ids == {1} and handles == {"gone"}


def test_no_journal_and_no_backup_reads_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(tgc, "journal_path", lambda: tmp_path / "absent.jsonl")
    assert tgc.read_journal() == []
    assert tgc.backup_journal() is None


def test_a_write_after_a_lost_journal_keeps_the_history(monkeypatch, tmp_path):
    """Appending to a fresh file would shadow the backup and forget everyone before."""
    p = _journal_at(monkeypatch, tmp_path)
    p.write_text(json.dumps(_w(1, "gone")) + "\n", encoding="utf-8")
    tgc.backup_journal()
    p.unlink()
    tgc.exclude_contacts([{"user_id": 2}])
    assert tgc.removed_after_filing(tgc.read_journal(), set())[0] == {1, 2}


def test_a_group_plan_skips_a_handle_only_exclusion():
    plan = tgc.plan_tagging([_member(1, "ByHand"), _member(2, "other")], {}, me_id=0,
                            tag="MTP", removed_handles={"byhand"})
    assert {r["user_id"]: r["action"] for r in plan} == {1: "previously-removed", 2: "add"}


def test_tag_members_passes_excluded_handles_to_the_planner(monkeypatch, tmp_path):
    _journal_at(monkeypatch, tmp_path)
    tgc.exclude_contacts([{"handle": "byhand"}])

    class _Me(_Client):
        async def get_me(self):
            return SimpleNamespace(id=0)

    async def _members(client, chat):
        return [_member(1, "byhand")]

    async def _notes(client, ids):
        return {}

    monkeypatch.setattr(tgc, "UserClient", lambda: _Me())
    monkeypatch.setattr(tgc, "_members", _members)
    monkeypatch.setattr(tgc, "_notes_for", _notes)
    res = asyncio.run(tgc.tag_members("t", tag="MTP"))
    assert res["plan"][0]["action"] == "previously-removed"


def test_a_reused_username_does_not_hide_a_current_contact(monkeypatch, tmp_path):
    """The removed person's old handle now belongs to someone still in the list."""
    present = User(id=5, first_name="New", last_name=None, username="gone")
    client = _Client(present=[present], entities={"gone": present})
    res = _run(monkeypatch, tmp_path, [_w(1, "gone")], client, [{"handle": "gone"}])
    assert res["previously_removed"] == []
    assert client.lookups == ["gone"]
