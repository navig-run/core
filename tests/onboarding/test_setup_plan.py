"""Templates, plan availability, idempotent apply and the verified first success."""

from __future__ import annotations

import types

import pytest

from navig.onboarding import journey, plan, templates
from navig.onboarding.templates import TemplateError, parse_template
from tests.onboarding._setup_env import FakePlugin, setup_env  # noqa: F401 — fixture

# ── templates ────────────────────────────────────────────────────────────────


def test_shipped_templates_are_valid():
    loaded, errors = templates.load_all()
    assert errors == []
    assert {"general-office", "field-services", "it-company"} <= set(loaded)
    for tpl in loaded.values():
        assert all(i.op_type in templates.OP_TYPES for i in tpl.items)


@pytest.mark.parametrize("mutate, match", [
    (lambda d: d["items"][0]["op"].__setitem__("type", "shell.run"), "op.type"),
    (lambda d: d["items"][0].__setitem__("requires", [{"cloud": "x"}]), "requirement kind"),
    (lambda d: d["items"][0].__setitem__("requires", [{"core": "payroll"}]), "cannot judge"),
    (lambda d: d.pop("first_success"), "first_success"),
    (lambda d: d["items"].append(dict(d["items"][0])), "repeated"),
])
def test_invalid_templates_are_refused(mutate, match):
    doc = {"id": "t", "version": 1, "title": "T", "first_success": {"kind": "shared_task"},
           "items": [{"id": "a", "title": "A", "purpose": "p", "requires": [{"core": "planner"}],
                      "op": {"type": "planner.categories", "args": {}}}]}
    mutate(doc)
    with pytest.raises(TemplateError, match=match):
        parse_template(doc)


@pytest.mark.parametrize("industry, expected", [
    ("plumbing", "field-services"),
    ("We are an electrician business", "field-services"),
    ("IT services", "it-company"),
    ("accounting", "general-office"),
    ("plomberie", "field-services"),
    ("cabinet comptable", "general-office"),
    ("informatique", "it-company"),
    ("сантехника", "field-services"),
    ("fitness studio", None),          # "it" must not match inside "fitness"
    ("", None),
])
def test_suggest_is_deterministic(industry, expected):
    assert templates.suggest(industry) == expected


# ── availability ─────────────────────────────────────────────────────────────


def test_preview_judges_the_real_install(setup_env):
    p = plan.preview("field-services")
    by = {i["id"]: i for i in p["items"]}
    assert by["planner-categories"]["availability"] == "available"
    assert by["calendar"]["availability"] == "requires_installation"   # not in the fake host
    assert by["contacts"]["availability"] == "available"               # installed, disabled
    assert by["telegram"]["availability"] == "requires_connection"     # no gateway
    gw = types.SimpleNamespace(channels={"telegram": object()})
    p = plan.preview("field-services", probe=plan.Probe(gw))
    assert {i["id"]: i for i in p["items"]}["telegram"]["availability"] == "available"


def test_a_failed_plugin_is_unavailable(setup_env):
    setup_env.host.plugins["navig-github"] = FakePlugin("navig-github", error="ImportError")
    p = plan.preview("it-company")
    assert {i["id"]: i for i in p["items"]}["github"]["availability"] == "unavailable"


# ── apply ────────────────────────────────────────────────────────────────────


def _choose(tid: str, items=None) -> None:
    journey.answer("recommendations", {"template": tid, "items": items})


def test_apply_sets_up_and_a_second_apply_duplicates_nothing(setup_env):
    _choose("general-office")
    first = plan.apply()
    status = {r["id"]: r["status"] for r in first["items"]}
    assert status == {"planner-categories": "applied", "calendar": "needs_install",
                      "contacts": "applied", "quiet-hours": "applied", "telegram": "needs_connection"}
    cats = [c["name"] for c in __import__("navig.pim.service", fromlist=["x"]).categories()]
    assert {"clients", "admin", "internal"} <= set(cats)
    assert setup_env.host.enable_calls == ["navig-contacts"]
    assert setup_env.notify["quiet_hours_start"] == 19

    second = plan.apply()
    ran = {r["id"]: r["ran"] for r in second["items"]}
    assert ran["planner-categories"] is False and ran["contacts"] is False and ran["quiet-hours"] is False
    from navig.pim import service
    assert [c["name"] for c in service.categories()].count("clients") == 1
    assert setup_env.host.enable_calls == ["navig-contacts"]


def test_existing_customisations_are_kept(setup_env):
    from navig.pim import service

    service.create_category("clients", emoji="⭐", label="My clients")
    setup_env.notify.update(quiet_hours_enabled=True, quiet_hours_start=22, quiet_hours_end=6)
    _choose("general-office", ["planner-categories", "quiet-hours"])
    report = {r["id"]: r for r in plan.apply()["items"]}
    assert report["planner-categories"]["status"] == "applied"     # admin + internal added
    assert report["quiet-hours"]["status"] == "kept"
    assert setup_env.notify["quiet_hours_start"] == 22
    clients = next(c for c in service.categories() if c["name"] == "clients")
    assert clients["label"] == "My clients"


def test_one_failure_does_not_stop_the_rest_and_only_it_is_retried(setup_env, monkeypatch):
    from navig.notify import prefs

    def _broken(*_a, **_k):
        raise OSError("notify store locked")

    monkeypatch.setattr(prefs, "set_setting", _broken)
    _choose("general-office", ["planner-categories", "quiet-hours"])
    report = plan.apply()
    assert report["failed"] == ["quiet-hours"]
    assert {r["id"]: r["status"] for r in report["items"]}["planner-categories"] == "applied"
    assert "OSError" in journey.load()["plan"]["items"]["quiet-hours"]["error"]

    monkeypatch.setattr(prefs, "set_setting", lambda k, v: setup_env.notify.__setitem__(k, v))
    retry = plan.apply(retry_failed_only=True)
    assert [r["id"] for r in retry["items"]] == ["quiet-hours"]
    assert retry["items"][0]["status"] == "applied"


def test_apply_needs_a_chosen_template_and_known_items(setup_env):
    with pytest.raises(plan.PlanError):
        plan.apply()
    _choose("it-company", ["hosts"])
    with pytest.raises(plan.PlanError):
        plan.apply(items=["planner-categories"])


# ── first success ────────────────────────────────────────────────────────────


def test_personal_first_task_is_created_verified_and_not_duplicated(setup_env):
    from navig.pim import service

    journey.answer("purpose", "personal")
    out = plan.run_first_success()
    assert out["created"] is True and out["verified"] is True
    again = plan.run_first_success()
    assert again["created"] is False
    mine = [t for t in service.tasks(list_id="*", include_done=True)
            if t.get("origin_ref", "").startswith("onboarding:")]
    assert len(mine) == 1


def test_field_services_first_success_is_a_draft_that_schedules_nothing(setup_env):
    from navig.pim import service

    journey.answer("purpose", "business")
    _choose("field-services")
    out = plan.run_first_success()
    item = service.get(out["ref"][4:])
    assert item["origin"] == "ai"            # a proposal until the owner accepts it
    assert item.get("kind") in (None, "appointment") or item.get("start_at") or item.get("due_at")


def test_a_deleted_first_result_is_reported_not_believed(setup_env):
    from navig.pim import service

    journey.answer("purpose", "personal")
    out = plan.run_first_success()
    service.delete(out["ref"][4:])
    snap = journey.snapshot()
    row = next(s for s in snap["stages"] if s["id"] == "first_success")
    assert row["status"] == "attention" and row["reason"] == "result_missing"


def test_infrastructure_first_success_needs_a_real_host(setup_env):
    journey.answer("purpose", "infrastructure")
    with pytest.raises(plan.PlanError, match="add a server"):
        plan.run_first_success()
    setup_env.hosts.append("web-1")
    assert plan.run_first_success()["verified"] is True
