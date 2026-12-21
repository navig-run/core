"""The setup journey: stages are judged from evidence, answers are validated, the record
survives what it does not understand, and an unreadable record is never overwritten."""

from __future__ import annotations

import json

import pytest

from navig.core.json_io import JsonReadError
from navig.onboarding import journey
from navig.onboarding.journey import Evidence, JourneyError, assess
from tests.onboarding._setup_env import setup_env  # noqa: F401 — fixture

HEALTHY = dict(config_writable=True, disk_free_mb=50_000, ai_checked=True, role="brain",
               paired_devices=0, hosts=0)


def _ev(**over) -> Evidence:
    return Evidence(**{**HEALTHY, **over})


def _stage(snap: dict, sid: str) -> dict:
    return next(s for s in snap["stages"] if s["id"] == sid)


# ── judgement (pure) ─────────────────────────────────────────────────────────


def test_fresh_install_shows_only_the_first_questions():
    snap = assess({}, _ev())
    assert [s["id"] for s in snap["stages"]] == ["welcome", "language", "installation_check", "purpose"]
    assert snap["next"] == "welcome"
    assert snap["ready"] is False


def test_personal_never_sees_business_stages():
    snap = assess({"purpose": "personal"}, _ev())
    ids = [s["id"] for s in snap["stages"]]
    assert "business_profile" not in ids and "team" not in ids and "recommendations" not in ids


def test_ready_needs_a_verified_first_success_not_a_flag():
    rec = {"purpose": "personal", "welcomed_at": "x",
           "first_success": {"kind": "private_reminder", "ref": "pim:1"}}
    ok = _ev(ai_default="Claude", ai_routable=True, first_success_found=True)
    assert assess(rec, ok)["ready"] is True
    gone = assess(rec, _ev(ai_default="Claude", ai_routable=True, first_success_found=False))
    assert gone["ready"] is False
    assert _stage(gone, "first_success")["status"] == "attention"
    assert _stage(gone, "first_success")["reason"] == "result_missing"


def test_ai_configured_but_not_working_is_attention_not_done():
    snap = assess({"purpose": "personal"}, _ev(ai_default="OpenAI", ai_routable=False))
    row = _stage(snap, "ai_connection")
    assert row["status"] == "attention" and row["action"] == "reconnect_ai"


def test_skipping_ai_is_limited_but_can_still_be_ready():
    rec = {"purpose": "personal", "skipped": ["ai_connection"],
           "first_success": {"kind": "private_reminder", "ref": "pim:1"}}
    snap = assess(rec, _ev(first_success_found=True))
    assert snap["ready"] is True
    assert "ai_connection" in snap["limited"]
    assert _stage(snap, "ai_connection")["status"] == "skipped"


def test_provider_probe_failure_is_could_not_check():
    snap = assess({"purpose": "personal"}, _ev(ai_checked=False))
    assert _stage(snap, "ai_connection")["reason"] == "could_not_check"


def test_low_disk_blocks_ready():
    rec = {"purpose": "personal", "first_success": {"kind": "private_reminder", "ref": "pim:1"}}
    snap = assess(rec, _ev(disk_free_mb=10, first_success_found=True))
    assert _stage(snap, "installation_check")["reason"] == "low_disk"
    assert snap["ready"] is False
    assert "installation_check" in _stage(snap, "ready")["missing"]


def test_business_plan_waits_for_profile_and_first_task_waits_for_plan():
    snap = assess({"purpose": "business"}, _ev())
    assert _stage(snap, "recommendations")["status"] == "blocked"
    assert _stage(snap, "first_success")["status"] == "blocked"
    rec = {"purpose": "business", "profile_confirmed_at": "x",
           "template": {"id": "field-services", "version": 1, "items": ["calendar", "planner-categories"]},
           "plan": {"items": {"planner-categories": {"status": "applied"}, "calendar": {"status": "failed"}}}}
    snap = assess(rec, _ev())
    row = _stage(snap, "recommendations")
    assert row["status"] == "attention" and row["failed"] == ["calendar"]
    assert _stage(snap, "first_success")["status"] == "blocked"


def test_team_is_honestly_unavailable_and_does_not_block():
    rec = {"purpose": "business", "profile_confirmed_at": "x",
           "template": {"id": "general-office", "version": 1, "items": ["planner-categories"]},
           "plan": {"items": {"planner-categories": {"status": "kept"}}},
           "first_success": {"kind": "shared_task", "ref": "pim:9"}}
    snap = assess(rec, _ev(ai_default="Claude", ai_routable=True, first_success_found=True))
    assert _stage(snap, "team")["status"] == "unavailable"
    assert snap["ready"] is True


def test_join_is_done_only_when_linked():
    assert _stage(assess({"purpose": "join"}, _ev(role="brain")), "join")["status"] == "pending"
    assert _stage(assess({"purpose": "join"}, _ev(role="node")), "join")["status"] == "done"


# ── answers and the record ───────────────────────────────────────────────────


def test_answers_validate(setup_env):
    with pytest.raises(JourneyError):
        journey.answer("purpose", "everything")
    with pytest.raises(JourneyError):
        journey.answer("language", "de")
    with pytest.raises(JourneyError):
        journey.answer("purpose", skip=True)
    with pytest.raises(JourneyError):
        journey.answer("installation_check", True)
    journey.answer("purpose", "business")
    assert journey.load()["purpose"] == "business"


def test_profile_keeps_known_fields_and_never_invents(setup_env):
    p = journey.normalize_profile({
        "industry": "  plumbing ", "team_size": "5", "locations": "Montpellier, Sète",
        "secret_field": "x", "company_name": "",
    })
    assert p == {"industry": "plumbing", "team_size": 5, "locations": ["Montpellier", "Sète"]}
    for bad in ({"timezone": "Paris"}, {"team_size": 0}, {"team_size": True}, {"language": "de"}):
        with pytest.raises(JourneyError):
            journey.normalize_profile(bad)


def test_choosing_the_same_template_keeps_results_a_different_one_starts_fresh(setup_env):
    journey.answer("recommendations", {"template": "field-services"})
    journey.update(lambda r: r["plan"]["items"].__setitem__("calendar", {"status": "applied"}))
    journey.answer("recommendations", {"template": "field-services", "items": ["calendar"]})
    assert journey.load()["plan"]["items"]["calendar"]["status"] == "applied"
    journey.answer("recommendations", {"template": "it-company"})
    assert journey.load()["plan"]["items"] == {}
    with pytest.raises(JourneyError):
        journey.answer("recommendations", {"template": "it-company", "items": ["nope"]})


def test_unknown_keys_from_a_newer_build_survive(setup_env):
    path = journey.record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"future_field": {"a": 1}, "purpose": "personal"}), encoding="utf-8")
    journey.answer("language", "fr")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["future_field"] == {"a": 1} and data["language"] == "fr"


def test_an_unreadable_record_is_never_overwritten(setup_env, monkeypatch):
    path = journey.record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps({"purpose": "business", "profile": {"industry": "plumbing"}})
    path.write_text(original, encoding="utf-8")

    def _locked(_p, *a, **k):
        raise PermissionError("locked")

    monkeypatch.setattr("navig.core.json_io.read_text_retrying", _locked)
    with pytest.raises(JsonReadError):
        journey.answer("language", "ru")
    assert path.read_text(encoding="utf-8") == original


def test_complete_is_refused_until_ready(setup_env):
    journey.answer("purpose", "personal")
    with pytest.raises(JourneyError, match="not ready"):
        journey.complete()
    assert "completed_at" not in journey.load()


def test_snapshot_survives_failing_probes(setup_env, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("provider store corrupt")

    monkeypatch.setattr("navig.providers.connect.resolve_default", _boom)
    monkeypatch.setattr("navig.store.os_devices.get_os_device_store", _boom)
    journey.answer("purpose", "personal")
    snap = journey.snapshot()
    assert _stage(snap, "ai_connection")["reason"] == "could_not_check"
    assert snap["evidence"]["probe_notes"]["ai"] == "RuntimeError"
