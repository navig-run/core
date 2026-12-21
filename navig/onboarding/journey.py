"""The setup journey — the one authoritative record of guided setup on an install.

Every surface (CLI ``navig setup``, the deck route ``/api/deck/onboarding``, the OS
web UI, the Orb, a phone) reads and writes THIS record through the brain, so a setup
started on one device resumes on another. The older records keep their narrower jobs:

* ``~/.navig/onboarding.json`` — the CLI engine's step artifact (what the terminal
  wizard ran). Read here as evidence, never rewritten.
* ``<config>/desktop/onboarding.json`` — the Orb's device-local UI progress (what
  THIS machine's desktop walked the user through). Device-local on purpose.

The record stores only DECISIONS (purpose, language, business profile, chosen template,
per-item plan results, the first-success reference). Whether a stage is done is
JUDGED by :func:`assess` from evidence gathered by :func:`gather_evidence` — a stage is
never "done" because a flag says so. ``assess`` is pure; the probes are separate, so
the judgement is unit-testable without a daemon.

Writes go through :func:`navig.core.json_io.load_json_for_update`: an unreadable
record aborts the write instead of being replaced by an empty one, and unknown keys a
newer build wrote survive a read-modify-write by this one.
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

RECORD_VERSION = 1

PURPOSES = ("personal", "business", "infrastructure", "join")
#: Languages guided setup is offered in (core/navig/locales).
LANGUAGES = ("en", "fr", "ru")

MIN_FREE_DISK_MB = 500

#: Stage order per purpose. Only relevant stages are shown — a personal setup never
#: sees the business profile, an install joining another never configures its own AI.
_BASE = ("welcome", "language", "installation_check", "purpose")
STAGES: dict[str | None, tuple[str, ...]] = {
    None: _BASE,
    "personal": (*_BASE, "ai_connection", "device_pairing", "first_success", "ready"),
    "business": (*_BASE, "business_profile", "recommendations", "ai_connection",
                 "device_pairing", "team", "first_success", "ready"),
    "infrastructure": (*_BASE, "ai_connection", "device_pairing", "first_success", "ready"),
    "join": (*_BASE, "join"),
}

#: Stages the user may skip. Skipping never fakes the evidence: a skipped AI connection
#: still reports `limited`, and the ready screen lists what was left out.
OPTIONAL_STAGES = frozenset({"ai_connection", "device_pairing", "team", "language"})

#: Business profile fields and their limits. Nothing else is stored.
_PROFILE_TEXT = {
    "company_name": 120, "industry": 80, "country": 80, "language": 8, "timezone": 64,
}
_PROFILE_LISTS = {"locations": 10, "goals": 10, "tools": 15, "channels": 6}
_TZ_RE = re.compile(r"^[A-Za-z]+(?:/[A-Za-z0-9_+-]+){1,2}$|^UTC$")

_lock = threading.Lock()


class JourneyError(ValueError):
    """An answer the journey refuses (unknown stage, invalid value, not skippable)."""


# ── storage ──────────────────────────────────────────────────────────────────


def record_path() -> Path:
    from navig.platform.paths import config_dir  # noqa: PLC0415

    return config_dir() / "onboarding" / "journey.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load() -> dict[str, Any]:
    """The record as stored (read-only use). Missing or corrupt → an empty record."""
    from navig.core.json_io import load_json_safe  # noqa: PLC0415

    data = load_json_safe(record_path(), default={})
    return data if isinstance(data, dict) else {}


def update(mutate) -> dict[str, Any]:
    """Read, apply ``mutate(record)`` in place, and durably write. Returns the record.

    Raises :class:`navig.core.json_io.JsonReadError` when the file exists but cannot be
    read — the caller reports it; nothing is overwritten.
    """
    from navig.core.json_io import atomic_write_json, load_json_for_update  # noqa: PLC0415

    path = record_path()
    with _lock:
        rec = load_json_for_update(path, default={})
        rec.setdefault("created_at", _now())
        mutate(rec)
        rec["version"] = RECORD_VERSION
        rec["updated_at"] = _now()
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(rec, path, indent=2, sort_keys=True)
    return rec


# ── answers ──────────────────────────────────────────────────────────────────


def normalize_profile(raw: Any) -> dict[str, Any]:
    """Keep only known business-profile fields, trimmed and bounded.

    Nothing is required: an empty profile is valid. Values are never invented here —
    a field that is absent or blank stays absent.
    """
    if not isinstance(raw, dict):
        raise JourneyError("profile must be an object")
    out: dict[str, Any] = {}
    for key, limit in _PROFILE_TEXT.items():
        v = raw.get(key)
        if v is None:
            continue
        if not isinstance(v, str):
            raise JourneyError(f"{key} must be text")
        v = " ".join(v.split())
        if not v:
            continue
        if len(v) > limit:
            raise JourneyError(f"{key} is longer than {limit} characters")
        out[key] = v
    if "timezone" in out and not _TZ_RE.match(out["timezone"]):
        raise JourneyError("timezone must look like Europe/Paris")
    if "language" in out and out["language"] not in LANGUAGES:
        raise JourneyError(f"language must be one of {', '.join(LANGUAGES)}")
    ts = raw.get("team_size")
    if ts not in (None, ""):
        if isinstance(ts, bool):
            raise JourneyError("team_size must be a whole number")
        try:
            n = int(ts)
        except (TypeError, ValueError) as exc:
            raise JourneyError("team_size must be a whole number") from exc
        if not 1 <= n <= 100_000:
            raise JourneyError("team_size must be between 1 and 100000")
        out["team_size"] = n
    for key, limit in _PROFILE_LISTS.items():
        v = raw.get(key)
        if v is None:
            continue
        if isinstance(v, str):
            v = [p for p in re.split(r"[,;\n]", v)]
        if not isinstance(v, list):
            raise JourneyError(f"{key} must be a list")
        items = []
        for item in v:
            if not isinstance(item, str):
                raise JourneyError(f"{key} entries must be text")
            item = " ".join(item.split())[:120]
            if item and item not in items:
                items.append(item)
        if len(items) > limit:
            raise JourneyError(f"{key} has more than {limit} entries")
        if items:
            out[key] = items
    return out


def answer(stage: str, value: Any = None, *, skip: bool = False) -> dict[str, Any]:
    """Record the user's answer for *stage* (or skip it). Returns the stored record."""
    if skip:
        if stage not in OPTIONAL_STAGES:
            raise JourneyError(f"'{stage}' cannot be skipped")

        def _skip(rec: dict[str, Any]) -> None:
            skipped = set(rec.get("skipped") or [])
            skipped.add(stage)
            rec["skipped"] = sorted(skipped)

        return update(_skip)

    if stage == "language":
        if value not in LANGUAGES:
            raise JourneyError(f"language must be one of {', '.join(LANGUAGES)}")
        return update(lambda r: (r.__setitem__("language", value), _unskip(r, stage)))
    if stage == "purpose":
        if value not in PURPOSES:
            raise JourneyError(f"purpose must be one of {', '.join(PURPOSES)}")
        return update(lambda r: r.__setitem__("purpose", value))
    if stage == "welcome":
        return update(lambda r: r.__setitem__("welcomed_at", r.get("welcomed_at") or _now()))
    if stage == "business_profile":
        profile = normalize_profile(value)
        return update(lambda r: (r.__setitem__("profile", profile),
                                 r.__setitem__("profile_confirmed_at", _now())))
    if stage == "recommendations":
        from navig.onboarding import templates  # noqa: PLC0415

        if not isinstance(value, dict) or not isinstance(value.get("template"), str):
            raise JourneyError("recommendations needs {template, items?}")
        tpl = templates.get(value["template"])
        if tpl is None:
            raise JourneyError(f"unknown template '{value['template']}'")
        items = value.get("items")
        if items is None:
            items = [i.id for i in tpl.items]
        if not isinstance(items, list) or any(tpl.item(i) is None for i in items):
            raise JourneyError("items must be ids from the template")

        def _choose(rec: dict[str, Any]) -> None:
            prev = rec.get("template") or {}
            rec["template"] = {"id": tpl.id, "version": tpl.version, "items": sorted(set(items))}
            # A different template starts a fresh plan; the same one keeps its results,
            # so re-choosing never re-runs what already worked.
            if prev.get("id") != tpl.id:
                rec["plan"] = {"items": {}}

        return update(_choose)
    raise JourneyError(f"'{stage}' is not answered directly")


def _unskip(rec: dict[str, Any], stage: str) -> None:
    rec["skipped"] = [s for s in rec.get("skipped") or [] if s != stage]


def reopen() -> dict[str, Any]:
    """Run setup again: keeps every answer, clears the finished mark."""
    return update(lambda r: r.pop("completed_at", None))


# ── evidence ─────────────────────────────────────────────────────────────────


@dataclass
class Evidence:
    """What the probes found. ``None`` means "could not tell" — never "fine"."""

    config_writable: bool | None = None
    disk_free_mb: int | None = None
    ai_default: str | None = None          # the resolved default connection's name
    ai_checked: bool = False               # False → the provider probe itself failed
    ai_routable: bool | None = None        # the default connection can take a request
    role: str | None = None                # brain | node | None
    paired_devices: int | None = None
    hosts: int | None = None
    cli_setup_finished: bool | None = None
    first_success_found: bool | None = None
    notes: dict[str, str] = field(default_factory=dict)


def gather_evidence(record: dict[str, Any] | None = None) -> Evidence:
    """Run the read-only probes. Each one is bounded and isolated: one failing probe
    leaves its field ``None`` and a note, and never fails the snapshot."""
    from navig.platform.paths import config_dir  # noqa: PLC0415

    rec = record if record is not None else load()
    ev = Evidence()
    cdir = config_dir()
    try:
        cdir.mkdir(parents=True, exist_ok=True)
        probe = cdir / ".onboarding-write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        ev.config_writable = True
    except OSError as exc:
        ev.config_writable = False
        ev.notes["config"] = type(exc).__name__
    try:
        ev.disk_free_mb = int(shutil.disk_usage(cdir).free // (1024 * 1024))
    except OSError as exc:
        ev.notes["disk"] = type(exc).__name__
    try:
        from navig.providers.connect import resolve_default  # noqa: PLC0415

        default = resolve_default(None)
        ev.ai_checked = True
        if default:
            ev.ai_default = str(default.get("name") or default.get("connection_id") or "default")
            ev.ai_routable = bool(default.get("is_routable"))
    except Exception as exc:  # noqa: BLE001 — a broken provider store is "could not tell"
        ev.notes["ai"] = type(exc).__name__
    try:
        from navig.onboarding.runner import configured_role, onboarding_finished  # noqa: PLC0415

        ev.role = configured_role(cdir)
        ev.cli_setup_finished = bool(onboarding_finished(cdir))
    except Exception as exc:  # noqa: BLE001
        ev.notes["role"] = type(exc).__name__
    try:
        from navig.store.os_devices import get_os_device_store  # noqa: PLC0415

        ev.paired_devices = sum(
            1 for d in get_os_device_store().list_devices() if (d.get("kind") or "remote") == "remote"
        )
    except Exception as exc:  # noqa: BLE001
        ev.notes["devices"] = type(exc).__name__
    try:
        from navig.config import ConfigManager  # noqa: PLC0415

        ev.hosts = len(ConfigManager().list_hosts())
    except Exception as exc:  # noqa: BLE001
        ev.notes["hosts"] = type(exc).__name__
    fs = rec.get("first_success") or {}
    if fs.get("ref"):
        try:
            from navig.onboarding.plan import verify_first_success  # noqa: PLC0415

            ev.first_success_found = verify_first_success(fs)
        except Exception as exc:  # noqa: BLE001
            ev.notes["first_success"] = type(exc).__name__
    return ev


# ── judgement ────────────────────────────────────────────────────────────────


def _stage(sid: str, status: str, reason: str, action: str = "none", **extra: Any) -> dict[str, Any]:
    """One stage row. ``reason``/``action`` are stable codes the surfaces localise."""
    row = {"id": sid, "status": status, "reason": reason, "action": action,
           "optional": sid in OPTIONAL_STAGES}
    row.update({k: v for k, v in extra.items() if v is not None})
    return row


def assess(record: dict[str, Any], ev: Evidence) -> dict[str, Any]:
    """Judge every stage from the record and the evidence. Pure.

    Stage status: ``done`` · ``pending`` (waiting for the user) · ``attention`` (a
    problem the user can act on) · ``skipped`` · ``unavailable`` (this build or install
    cannot offer it) · ``blocked`` (an earlier stage must be done first).
    """
    purpose = record.get("purpose") if record.get("purpose") in PURPOSES else None
    skipped = set(record.get("skipped") or [])
    plan_items = ((record.get("plan") or {}).get("items")) or {}
    tpl = record.get("template") or {}
    rows: dict[str, dict[str, Any]] = {}

    rows["welcome"] = _stage("welcome", "done" if record.get("welcomed_at") else "pending",
                             "welcomed" if record.get("welcomed_at") else "not_started", "get_started")
    if record.get("language") in LANGUAGES:
        rows["language"] = _stage("language", "done", "chosen", value=record["language"])
    elif "language" in skipped:
        rows["language"] = _stage("language", "skipped", "follows_system")
    else:
        rows["language"] = _stage("language", "pending", "not_chosen", "choose_language")

    if ev.config_writable is False:
        rows["installation_check"] = _stage("installation_check", "attention", "config_not_writable", "view_details")
    elif ev.disk_free_mb is not None and ev.disk_free_mb < MIN_FREE_DISK_MB:
        rows["installation_check"] = _stage("installation_check", "attention", "low_disk", "view_details",
                                            disk_free_mb=ev.disk_free_mb)
    elif ev.config_writable is None:
        rows["installation_check"] = _stage("installation_check", "attention", "could_not_check", "retry")
    else:
        rows["installation_check"] = _stage("installation_check", "done", "healthy",
                                            disk_free_mb=ev.disk_free_mb)

    rows["purpose"] = (_stage("purpose", "done", "chosen", value=purpose) if purpose
                       else _stage("purpose", "pending", "not_chosen", "choose_purpose"))

    if record.get("profile_confirmed_at"):
        rows["business_profile"] = _stage("business_profile", "done", "confirmed")
    else:
        rows["business_profile"] = _stage("business_profile", "pending", "not_described", "describe_business")

    if not tpl.get("id"):
        rows["recommendations"] = _stage("recommendations", "pending", "not_chosen", "review_plan")
    else:
        chosen = tpl.get("items") or []
        states = [(plan_items.get(i) or {}).get("status") for i in chosen]
        failed = [i for i, s in zip(chosen, states) if s == "failed"]
        not_run = [i for i, s in zip(chosen, states) if s is None]
        if failed:
            rows["recommendations"] = _stage("recommendations", "attention", "some_failed", "retry_failed",
                                             template=tpl["id"], failed=failed)
        elif not_run:
            rows["recommendations"] = _stage("recommendations", "pending", "not_applied", "apply_plan",
                                             template=tpl["id"])
        else:
            rows["recommendations"] = _stage("recommendations", "done", "applied", template=tpl["id"])

    if ev.ai_default and ev.ai_routable:
        rows["ai_connection"] = _stage("ai_connection", "done", "connected", value=ev.ai_default)
    elif ev.ai_default:
        rows["ai_connection"] = _stage("ai_connection", "attention", "not_working", "reconnect_ai",
                                       value=ev.ai_default)
    elif "ai_connection" in skipped:
        rows["ai_connection"] = _stage("ai_connection", "skipped", "limited_features", "connect_ai")
    elif not ev.ai_checked:
        rows["ai_connection"] = _stage("ai_connection", "attention", "could_not_check", "retry")
    else:
        rows["ai_connection"] = _stage("ai_connection", "pending", "not_connected", "connect_ai")

    if ev.paired_devices:
        rows["device_pairing"] = _stage("device_pairing", "done", "paired", count=ev.paired_devices)
    elif "device_pairing" in skipped:
        rows["device_pairing"] = _stage("device_pairing", "skipped", "skipped", "pair_phone")
    else:
        rows["device_pairing"] = _stage("device_pairing", "pending", "not_paired", "pair_phone")

    # Inviting employees needs the organization model (docs/architecture/business-onboarding.md),
    # which this build does not have. Said plainly, never hidden behind a button.
    rows["team"] = _stage("team", "skipped" if "team" in skipped else "unavailable", "not_available_yet")

    fs = record.get("first_success") or {}
    if fs.get("ref") and ev.first_success_found:
        rows["first_success"] = _stage("first_success", "done", "verified", kind=fs.get("kind"))
    elif fs.get("ref") and ev.first_success_found is False:
        rows["first_success"] = _stage("first_success", "attention", "result_missing", "try_again",
                                       kind=fs.get("kind"))
    elif fs.get("ref"):
        rows["first_success"] = _stage("first_success", "attention", "could_not_check", "retry")
    else:
        rows["first_success"] = _stage("first_success", "pending", "not_done", "do_first_task")

    if ev.role == "node":
        rows["join"] = _stage("join", "done", "linked")
    else:
        rows["join"] = _stage("join", "pending", "not_linked", "link_device")

    order = STAGES[purpose]
    # A stage that depends on an unfinished one is blocked, not pending: the business
    # plan needs a confirmed profile, and the first task needs a plan.
    deps = {"recommendations": "business_profile", "first_success": "recommendations"}
    for sid, dep in deps.items():
        if sid in order and dep in order and rows[dep]["status"] not in ("done",) \
                and rows[sid]["status"] == "pending":
            rows[sid] = _stage(sid, "blocked", f"needs_{dep}", "none")

    essential = [s for s in order if s not in OPTIONAL_STAGES and s not in ("ready", "welcome", "team")]
    missing = [s for s in essential if rows[s]["status"] != "done"]
    limited = [s for s in order if s in ("ai_connection", "device_pairing")
               and rows[s]["status"] != "done"]
    ready = purpose is not None and not missing and "ready" in order
    rows["ready"] = _stage("ready", "done" if ready else "blocked",
                           "ready" if ready else "essential_missing",
                           missing=missing or None, limited=limited or None)

    stages = [rows[s] for s in order]
    nxt = next((r["id"] for r in stages if r["status"] in ("pending", "attention")), None)
    return {
        "version": RECORD_VERSION,
        "purpose": purpose,
        "language": record.get("language"),
        "profile": record.get("profile") or {},
        "template": tpl or None,
        "plan": {"items": plan_items},
        "first_success": fs or None,
        "stages": stages,
        "next": nxt,
        "ready": ready,
        "limited": limited,
        "completed_at": record.get("completed_at"),
        "evidence": {
            "disk_free_mb": ev.disk_free_mb, "role": ev.role,
            "paired_devices": ev.paired_devices, "hosts": ev.hosts,
            "cli_setup_finished": ev.cli_setup_finished,
            "probe_notes": dict(ev.notes) or None,
        },
    }


def snapshot() -> dict[str, Any]:
    """The journey as every surface shows it: record + evidence, judged."""
    rec = load()
    return assess(rec, gather_evidence(rec))


def complete() -> dict[str, Any]:
    """Mark setup finished — only when the evidence says it is ready."""
    snap = snapshot()
    if not snap["ready"]:
        missing = next(s for s in snap["stages"] if s["id"] == "ready").get("missing") or []
        raise JourneyError(f"not ready yet: {', '.join(missing) or 'choose a purpose'}")
    update(lambda r: r.__setitem__("completed_at", r.get("completed_at") or _now()))
    return snapshot()
