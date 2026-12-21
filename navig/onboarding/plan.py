"""Turn a business template into a judged plan, apply it, and prove the first success.

* :func:`preview` judges every template item against THIS install — the plugin host,
  the live gateway's channels, the core stores — and says, per item, ``available``,
  ``requires_installation``, ``requires_connection`` or ``unavailable``. Nothing runs.
* :func:`apply` runs the typed operation of each chosen item and records the outcome in
  the journey, item by item. Each operation is idempotent and keeps what the user
  already set up (an existing category, enabled plugin or quiet-hours window is
  ``kept``, never overwritten), so applying twice, or retrying only the failures, never
  duplicates anything. One failing item never undoes or blocks the others.
* :func:`run_first_success` creates the path's first real result through the planner's
  own write path, with an ``origin_ref`` so a retry cannot create a second one, and
  :func:`verify_first_success` reads it back.

The only operations are the ones in :data:`navig.onboarding.templates.OP_TYPES`. A model
may SUGGEST a template; it can never add an operation — there is no path from text to
a command here.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from navig.onboarding import journey, templates

_log = logging.getLogger(__name__)

#: Item outcomes recorded in the journey. ``failed`` is the only one retried.
DONE_STATES = frozenset({"applied", "kept", "connected"})
WAITING_STATES = frozenset({"needs_install", "needs_connection"})

_RANK = {"available": 0, "requires_connection": 1, "requires_installation": 2, "unavailable": 3}


class PlanError(ValueError):
    """The plan cannot be applied as asked (unknown template, no template chosen …)."""


# ── availability ─────────────────────────────────────────────────────────────


class Probe:
    """The live facts availability is judged from. The gateway is optional: from the
    CLI there is no running channel to see, and a connection is then "requires
    connection" unless its config proves otherwise."""

    def __init__(self, gateway: Any = None) -> None:
        self.gateway = gateway
        self._host = None

    def plugin(self, plugin_id: str) -> tuple[str, str | None]:
        try:
            from navig.plugins.host import get_plugin_host, wire_state  # noqa: PLC0415

            if self._host is None:
                self._host = get_plugin_host()
            p = self._host.get(plugin_id)
        except Exception as exc:  # noqa: BLE001 — an unreadable plugin store is "unavailable"
            return "unavailable", type(exc).__name__
        if p is None:
            return "requires_installation", None
        state = wire_state(p)
        if state in ("wired", "disabled", "shadowed"):
            return "available", state
        return "unavailable", state

    def connection(self, name: str) -> tuple[str, str | None]:
        if name == "telegram":
            channels = getattr(self.gateway, "channels", None) or {}
            if channels.get("telegram") is not None:
                return "available", "bot running"
            return "requires_connection", None
        return "unavailable", "unknown connection"

    def core(self, name: str) -> tuple[str, str | None]:
        # Core capabilities ship with every install; importing proves it.
        mod = {"planner": "navig.pim.service", "notify": "navig.notify.prefs",
               "hosts": "navig.config"}.get(name)
        if mod is None:
            return "unavailable", "unknown capability"
        try:
            __import__(mod)
        except Exception as exc:  # noqa: BLE001
            return "unavailable", type(exc).__name__
        return "available", None


def item_availability(item: templates.TemplateItem, probe: Probe) -> tuple[str, list[str]]:
    """The worst availability across the item's requirements, and the details."""
    worst = "available"
    details: list[str] = []
    for req in item.requires:
        fn = getattr(probe, req.kind)
        state, detail = fn(req.name)
        if detail:
            details.append(f"{req.kind}:{req.name}={detail}")
        if _RANK[state] > _RANK[worst]:
            worst = state
    return worst, details


def preview(template_id: str, *, probe: Probe | None = None,
            record: dict[str, Any] | None = None) -> dict[str, Any]:
    """The plan for *template_id* as it would apply on this install. Read-only."""
    tpl = templates.get(template_id)
    if tpl is None:
        raise PlanError(f"unknown template '{template_id}'")
    probe = probe or Probe()
    rec = record if record is not None else journey.load()
    done = (((rec.get("plan") or {}).get("items")) or {}) if (rec.get("template") or {}).get("id") == tpl.id else {}
    items = []
    for pub, item in zip(tpl.public()["items"], tpl.items):
        availability, details = item_availability(item, probe)
        pub.update({
            "availability": availability,
            "details": details,
            "result": done.get(item.id),
        })
        items.append(pub)
    counts: dict[str, int] = {}
    for i in items:
        counts[i["availability"]] = counts.get(i["availability"], 0) + 1
    out = tpl.public()
    out["items"] = items
    out["counts"] = counts
    return out


def list_templates(*, probe: Probe | None = None) -> dict[str, Any]:
    """Every valid template with its item availability, plus any file that failed."""
    loaded, errors = templates.load_all()
    probe = probe or Probe()
    rows = []
    for tid in sorted(loaded):
        p = preview(tid, probe=probe, record={})
        rows.append({
            "id": tid, "title": p["title"], "summary": p["summary"], "version": p["version"],
            "counts": p["counts"], "first_success": p["first_success"],
        })
    return {"templates": rows, "errors": errors}


# ── operations ───────────────────────────────────────────────────────────────


def _op_planner_categories(args: dict[str, Any]) -> tuple[str, str]:
    from navig.pim import service  # noqa: PLC0415

    wanted = args.get("categories") or []
    have = {c.get("name") for c in service.categories(include_archived=True)}
    created = []
    for cat in wanted:
        name = str(cat.get("name") or "").strip()
        if not name or name in have:
            continue
        service.create_category(name, emoji=str(cat.get("emoji") or ""),
                                label=cat.get("label"), color=str(cat.get("color") or ""))
        created.append(name)
    if not created:
        return "kept", "categories already present"
    return "applied", "created " + ", ".join(created)


def _op_plugin_enable(args: dict[str, Any]) -> tuple[str, str]:
    from navig.plugins.host import get_plugin_host  # noqa: PLC0415

    pid = str(args.get("plugin") or "")
    host = get_plugin_host()
    p = host.get(pid)
    if p is None:
        # Installing code is the Bay's decision, not setup's: say what is needed.
        return "needs_install", f"{pid} is not installed"
    if p.enabled:
        return "kept", f"{pid} already enabled"
    host.enable(pid)
    if not (host.get(pid) or p).enabled:
        return "failed", f"{pid} did not enable"
    return "applied", f"enabled {pid}"


def _op_notify_quiet_hours(args: dict[str, Any]) -> tuple[str, str]:
    from navig.notify import prefs  # noqa: PLC0415

    current = prefs.get_settings()
    if current.get("quiet_hours_enabled"):
        return "kept", (f"kept your quiet hours "
                        f"{current.get('quiet_hours_start')}:00–{current.get('quiet_hours_end')}:00")
    start, end = int(args.get("start", 19)), int(args.get("end", 8))
    if not (0 <= start <= 23 and 0 <= end <= 23):
        return "failed", "quiet hours must be between 0 and 23"
    prefs.set_setting("quiet_hours_start", start)
    prefs.set_setting("quiet_hours_end", end)
    prefs.set_setting("quiet_hours_enabled", True)
    after = prefs.get_settings()
    if not (after.get("quiet_hours_enabled") and after.get("quiet_hours_start") == start):
        return "failed", "quiet hours did not save"
    return "applied", f"quiet {start}:00–{end}:00"


def _make_check_connection(probe: Probe):
    def _op(args: dict[str, Any]) -> tuple[str, str]:
        name = str(args.get("connection") or "")
        state, detail = probe.connection(name)
        if state == "available":
            return "connected", detail or f"{name} connected"
        return "needs_connection", f"connect {name} to use this"
    return _op


def _op_check_hosts(args: dict[str, Any]) -> tuple[str, str]:
    from navig.config import ConfigManager  # noqa: PLC0415

    n = len(ConfigManager().list_hosts())
    if n:
        return "connected", f"{n} host(s) configured"
    return "needs_connection", "add a server to use this"


def _operations(probe: Probe) -> dict[str, Any]:
    return {
        "planner.categories": _op_planner_categories,
        "plugin.enable": _op_plugin_enable,
        "notify.quiet_hours": _op_notify_quiet_hours,
        "check.connection": _make_check_connection(probe),
        "check.hosts": _op_check_hosts,
    }


def apply(*, items: list[str] | None = None, retry_failed_only: bool = False,
          probe: Probe | None = None) -> dict[str, Any]:
    """Apply the chosen template's items and record each outcome. Returns the report.

    ``items`` narrows to those ids (selective activation); ``retry_failed_only`` runs
    only the items whose last outcome was ``failed``. An item already ``applied``,
    ``kept`` or ``connected`` is not run again.
    """
    rec = journey.load()
    chosen = rec.get("template") or {}
    tpl = templates.get(chosen.get("id") or "")
    if tpl is None:
        raise PlanError("choose a template first")
    if tpl.version != chosen.get("version"):
        # A newer template version: keep the recorded results; new items simply have none.
        journey.update(lambda r: r["template"].__setitem__("version", tpl.version))
    selected = list(chosen.get("items") or [i.id for i in tpl.items])
    if items is not None:
        unknown = [i for i in items if i not in selected]
        if unknown:
            raise PlanError(f"not part of the chosen plan: {', '.join(unknown)}")
        selected = list(items)
    previous = ((rec.get("plan") or {}).get("items")) or {}
    probe = probe or Probe()
    ops = _operations(probe)
    report: list[dict[str, Any]] = []
    results: dict[str, dict[str, Any]] = {}
    for iid in selected:
        item = tpl.item(iid)
        if item is None:
            continue
        last = (previous.get(iid) or {}).get("status")
        if retry_failed_only and last != "failed":
            continue
        if last in DONE_STATES:
            report.append({"id": iid, "status": last, "note": "already done", "ran": False})
            continue
        try:
            status, note = ops[item.op_type](item.op_args)
            error = None
        except Exception as exc:  # noqa: BLE001 — one item's failure is recorded, not raised
            _log.warning("onboarding item %s failed: %s", iid, exc)
            status, note, error = "failed", "", f"{type(exc).__name__}: {exc}"[:300]
        entry = {"status": status, "note": note, "at": journey._now()}
        if error:
            entry["error"] = error
        results[iid] = entry
        report.append({"id": iid, "status": status, "note": note, "error": error, "ran": True})

    def _record(r: dict[str, Any]) -> None:
        plan = r.setdefault("plan", {})
        plan.setdefault("items", {}).update(results)
        plan["applied_at"] = journey._now()

    if results:
        journey.update(_record)
    summary: dict[str, int] = {}
    for row in report:
        summary[row["status"]] = summary.get(row["status"], 0) + 1
    return {"template": tpl.id, "items": report, "summary": summary,
            "failed": [r["id"] for r in report if r["status"] == "failed"]}


# ── first success ────────────────────────────────────────────────────────────

_PERSONAL_DEFAULT = {"kind": "private_reminder", "title": "Try NAVIG: plan something for tomorrow"}
_INFRA_DEFAULT = {"kind": "host_health", "title": "Check your first server"}


def first_success_spec(record: dict[str, Any]) -> dict[str, Any]:
    """What the first success is for this journey's purpose and template."""
    purpose = record.get("purpose")
    if purpose == "business":
        tpl = templates.get((record.get("template") or {}).get("id") or "")
        if tpl is None:
            raise PlanError("choose a template first")
        return {**tpl.first_success, "template": tpl.id}
    if purpose == "infrastructure":
        return dict(_INFRA_DEFAULT)
    if purpose == "personal":
        return dict(_PERSONAL_DEFAULT)
    raise PlanError("choose how you will use NAVIG first")


def _origin_ref(spec: dict[str, Any]) -> str:
    return f"onboarding:first-success:{spec.get('template') or spec['kind']}"


def _tomorrow_at(hour: int) -> str:
    t = (datetime.now().astimezone() + timedelta(days=1)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return t.isoformat(timespec="minutes")


def _find_by_origin(ref: str) -> dict[str, Any] | None:
    from navig.pim import service  # noqa: PLC0415

    for t in service.tasks(list_id="*", include_done=True):
        if t.get("origin_ref") == ref:
            return t
    for a in service.agenda(include_done=True):
        if a.get("origin_ref") == ref:
            return a
    return None


def run_first_success(*, title: str | None = None) -> dict[str, Any]:
    """Create the first real result for this journey and prove it exists.

    The user approves by calling this (the surfaces show the exact title first). A
    repeated call returns the existing result — ``origin_ref`` makes the write
    idempotent, and the stored reference makes the read-back exact.
    """
    rec = journey.load()
    spec = first_success_spec(rec)
    kind = spec["kind"]
    title = " ".join((title or spec.get("title") or "").split())[:120] or spec.get("title", "")
    existing = rec.get("first_success") or {}
    if existing.get("kind") == kind and existing.get("ref") and verify_first_success(existing):
        return {"created": False, **existing, "verified": True}

    if kind == "host_health":
        from navig.config import ConfigManager  # noqa: PLC0415

        hosts = ConfigManager().list_hosts()
        if not hosts:
            raise PlanError("add a server first — then NAVIG can show its health")
        result = {"kind": kind, "ref": f"host:{hosts[0]}", "title": f"{hosts[0]} is connected"}
    else:
        from navig.pim import service  # noqa: PLC0415

        ref = _origin_ref(spec)
        category = spec.get("category")
        if kind == "draft_intervention":
            # origin="ai" makes it a PROPOSAL: listed for the owner to accept, scheduling
            # nothing (no reminder, no notification) until they do.
            item = service.create_appointment(title, _tomorrow_at(9), origin="ai", origin_ref=ref,
                                              notes="Created during setup. Accept it to schedule it.")
        else:
            item = service.create_task(title=title, category=category, due_at=_tomorrow_at(9),
                                       origin="onboarding", origin_ref=ref,
                                       notes="Created during setup.")
        item = item or _find_by_origin(ref)
        if not item or not item.get("id"):
            raise PlanError("the first task could not be created")
        result = {"kind": kind, "ref": f"pim:{item['id']}", "title": item.get("title") or title,
                  "origin_ref": ref}
    result["created_at"] = journey._now()
    verified = verify_first_success(result)
    if verified:
        result["verified_at"] = journey._now()
    journey.update(lambda r: r.__setitem__("first_success", result))
    return {"created": True, **result, "verified": verified}


def verify_first_success(fs: dict[str, Any]) -> bool:
    """Read the first-success result back from its own store. True only if it exists."""
    ref = str(fs.get("ref") or "")
    if ref.startswith("pim:"):
        from navig.pim import service  # noqa: PLC0415

        try:
            item = service.get(ref[4:])
        except Exception:  # noqa: BLE001 — NotFound and a missing store both mean "not there"
            return False
        return bool(item and item.get("id") == ref[4:])
    if ref.startswith("host:"):
        from navig.config import ConfigManager  # noqa: PLC0415

        return ref[5:] in ConfigManager().list_hosts()
    return False
