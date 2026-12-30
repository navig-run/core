"""Per-type delivery policy, and the one place that decides whether Telegram gets a message.

The matrix answers "which channels"; this answers "now, later, or not at all" for one
type: pause it, send only when it changed, cap how often, require a priority, or collect
it into a daily digest. The same :func:`gate` serves ``router.dispatch`` and
``publish``, so the settings page, "Why did I get this?" and the actual send can never
disagree. Nothing here deletes anything: a held message is still in the Feed, with the
rule that held it written on the row.

Order: master switch → the type's Telegram cell → pause → minimum priority → quiet hours →
only changes → cooldown → digest → acknowledged or snoozed → chat → sound.

A pause or a mute never queues: what arrived meanwhile stays in the Feed and is not
replayed on resume. Only ``digest`` holds messages for later.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("navig.notify.policy")

_PREFIX = "policy:"
_LAST = "policy_last:"
FOREVER = -1

DEFAULTS: dict[str, Any] = {
    "paused_until": None,
    "pause_scope": "telegram",
    "delivery": "immediate",
    "only_changes": False,
    "cooldown_minutes": 0,
    "min_priority": "",
}
_RANK = {"low": 0, "normal": 1, "high": 2, "critical": 3}
#: Someone is waiting on these, or the message is useless a few hours later: a daily
#: digest would quietly break them.
NO_DIGEST = frozenset(
    {
        "approval", "approval_resume", "mail_otp", "security_alert", "breach_alert", "appointment",
        "reminder", "medication", "water", "webflow_needs_user", "agent_needs_input", "system_alert",
        "mail_send_problem", "weigh_in", "habits_checkin",
    }
)


# ── storage ──────────────────────────────────────────────────────────────────


def _read(key: str) -> dict[str, Any]:
    from navig.notify import prefs

    try:
        data = json.loads(prefs.get_raw(key) or "{}")
    except Exception:  # noqa: BLE001 — an unreadable policy means the default: deliver
        logger.warning("notify: %s is unreadable, using the defaults", key, exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def get(type_key: str, *, now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    raw = _read(_PREFIX + type_key)
    out = {k: raw.get(k, v) for k, v in DEFAULTS.items()}
    until = out["paused_until"]
    if until is not None and until != FOREVER and float(until) <= now:
        out["paused_until"] = None  # an expired pause is no pause
    out["is_default"] = all(
        out[k] == v for k, v in DEFAULTS.items() if k != "pause_scope" or out["paused_until"]
    )
    return out


def all_set() -> dict[str, dict[str, Any]]:
    from navig.notify import store

    store.init_db()
    rows = store.conn().execute(
        "SELECT key FROM notify_settings WHERE key LIKE ?", (_PREFIX + "%",)
    ).fetchall()
    found = {str(r["key"])[len(_PREFIX) :]: None for r in rows}
    out = {k: get(k) for k in found}
    return {k: v for k, v in out.items() if not v["is_default"]}


def _validated(type_key: str, patch: dict[str, Any]) -> dict[str, Any]:
    from navig.core.coerce import coerce_bool

    out: dict[str, Any] = {}
    for key, value in patch.items():
        if key == "is_default":
            continue
        if key not in DEFAULTS:
            raise ValueError(f"unknown policy field: {key}")
        if key == "paused_until":
            if value is None:
                out[key] = None
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("paused_until is a time in seconds, -1, or null")
            if value != FOREVER and value < 0:
                raise ValueError("paused_until is a time in seconds, -1, or null")
            out[key] = value
        elif key == "pause_scope":
            if value not in ("telegram", "all"):
                raise ValueError("pause_scope is telegram or all")
            out[key] = value
        elif key == "delivery":
            if value not in ("immediate", "digest"):
                raise ValueError("delivery is immediate or digest")
            if value == "digest" and not digest_allowed(type_key):
                raise ValueError("These messages need you when they happen, so they can't wait for a digest.")
            out[key] = value
        elif key == "only_changes":
            out[key] = coerce_bool(value, default=False)
        elif key == "cooldown_minutes":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10080:
                raise ValueError("cooldown_minutes is 0 to 10080")
            out[key] = int(value)
        elif key == "min_priority":
            if value not in ("", *_RANK):
                raise ValueError("min_priority is low, normal, high, critical or empty")
            out[key] = value
    return out


def set_policy(type_key: str, patch: dict[str, Any] | None) -> dict[str, Any]:
    """Merge *patch* into the type's policy (``None`` resets it). Returns the stored state.

    The read and the write share one transaction, so an edit in NAVIG OS and one in the
    Deck that touch different fields both survive.
    """
    from navig.notify import prefs, store
    from navig.storage.tx_helpers import begin_immediate

    if not prefs._is_known_type(type_key):
        raise ValueError(f"unknown notification type: {type_key}")
    clean = _validated(type_key, patch) if patch is not None else None
    store.init_db()
    c = store.conn()
    with begin_immediate(c):
        if clean is None:
            c.execute("DELETE FROM notify_settings WHERE key = ?", (_PREFIX + type_key,))
        else:
            row = c.execute(
                "SELECT value FROM notify_settings WHERE key = ?", (_PREFIX + type_key,)
            ).fetchone()
            try:
                cur = json.loads(row["value"]) if row else {}
            except (ValueError, TypeError):
                cur = {}
            cur = {**(cur if isinstance(cur, dict) else {}), **clean}
            c.execute(
                "INSERT INTO notify_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_PREFIX + type_key, json.dumps(cur)),
            )
    return get(type_key)


def digest_allowed(type_key: str) -> bool:
    return type_key not in NO_DIGEST


# ── what counts as "changed" ─────────────────────────────────────────────────

_VOLATILE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?|\b\d{1,2}:\d{2}(?::\d{2})?\b"
)


def fingerprint(title: str, body: str, data: dict[str, Any] | None = None) -> str:
    """The state a message reports. A producer that knows it passes ``data["state_key"]``;
    otherwise it is the words without dates and clock times, so "nothing changed, but it
    is Tuesday" is not a change."""
    state = str((data or {}).get("state_key") or "")
    text = state or _VOLATILE.sub("", f"{title}\n{body}")
    return hashlib.sha1(" ".join(text.split()).encode("utf-8", "replace")).hexdigest()[:16]


def note_sent(type_key: str, title: str, body: str, data: dict[str, Any] | None = None) -> None:
    """Remember what Telegram accepted last — only for a type whose policy needs it."""
    try:
        p = get(type_key)
        if not (p["only_changes"] or p["cooldown_minutes"]):
            return
        from navig.notify import store

        c = store.conn()
        with c:
            c.execute(
                "INSERT INTO notify_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_LAST + type_key, json.dumps({"fp": fingerprint(title, body, data), "at": time.time()})),
            )
    except Exception:  # noqa: BLE001 — bookkeeping never costs a delivery
        logger.debug("policy last-sent note failed", exc_info=True)


# ── the decision ─────────────────────────────────────────────────────────────


@dataclass
class Decision:
    """Which of the enabled channels stay, and every rule that had a say."""

    channels: list[str]
    #: channel → the rule that held it back
    held: dict[str, str] = field(default_factory=dict)
    steps: list[dict[str, str]] = field(default_factory=list)

    def step(self, rule: str, result: str, text: str) -> None:
        self.steps.append({"rule": rule, "result": result, "text": text})

    def hold(self, rule: str, channels: list[str], text: str) -> None:
        for ch in channels:
            if ch in self.channels:
                self.channels.remove(ch)
                self.held[ch] = rule
        self.step(rule, "held", text)


def _when(ts: float) -> str:
    from navig.notify import clock

    return clock.local_now(ts).strftime("%Y-%m-%d %H:%M")


def gate(
    type_key: str,
    title: str,
    body: str,
    *,
    priority: str,
    settings: dict[str, Any],
    channels: list[str],
    data: dict[str, Any] | None = None,
    quiet: bool = True,
    now: float | None = None,
) -> Decision:
    """Apply the policy to *channels* (already master- and matrix-filtered).

    ``quiet=False`` is for producers that own their timing (``publish``): their messages
    were always sent at the time the operator scheduled, quiet hours or not.
    """
    data = data or {}
    now = time.time() if now is None else now
    d = Decision(list(channels))
    d.step("master", "pass", "Notifications are on.")
    if "telegram" in channels:
        d.step("channel", "pass", "Telegram is on for this source.")
    else:
        d.step("channel", "info", "Telegram is off for this source.")

    try:
        p = get(type_key, now=now)
    except Exception:  # noqa: BLE001 — a broken store must not cost a delivery
        logger.warning("notify: policy for %r unreadable, delivering", type_key, exc_info=True)
        p = {**DEFAULTS, "is_default": True}

    until = p["paused_until"]
    if until is not None:
        when = "until you resume it" if until == FOREVER else f"until {_when(float(until))}"
        targets = list(channels) if p["pause_scope"] == "all" else ["telegram"]
        d.hold("paused", targets, f"This source is paused {when}.")

    if p["min_priority"] and _RANK.get(priority, 1) < _RANK[p["min_priority"]]:
        d.hold("min_priority", ["telegram"],
               f"Its priority is {priority}; you asked for {p['min_priority']} or higher.")

    if quiet:
        from navig.notify import clock

        if clock.quiet_active(settings, now if data.get("_clock") else None):
            keep = {"deck"}
            if priority == "critical":
                d.step("quiet_hours", "pass", "Quiet hours are active; critical alerts still come through.")
                keep = set(d.channels)
            elif "pushover" in d.channels:
                from navig.notify import pushover

                if pushover.pushover_priority(priority) == 2:
                    keep.add("pushover")
            blocked = [c for c in d.channels if c not in keep]
            if blocked:
                d.hold("quiet_hours", blocked, f"Quiet hours are active ({clock.zone().name}).")
        elif settings.get("quiet_hours_enabled"):
            d.step("quiet_hours", "pass", "Outside quiet hours.")
    elif settings.get("quiet_hours_enabled"):
        d.step("quiet_hours", "info", "This source keeps its own schedule, so quiet hours don't apply.")

    if "telegram" in d.channels and (p["only_changes"] or p["cooldown_minutes"]):
        last = _read(_LAST + type_key)
        if p["only_changes"] and last.get("fp") == fingerprint(title, body, data):
            d.hold("only_changes", ["telegram"], "Nothing changed since the last one you got.")
        elif p["cooldown_minutes"] and priority != "critical":
            ready = float(last.get("at") or 0) + p["cooldown_minutes"] * 60
            if now < ready:
                d.hold("cooldown", ["telegram"], f"At most one every {p['cooldown_minutes']} min; next after {_when(ready)}.")

    if "telegram" in d.channels and p["delivery"] == "digest" and priority != "critical":
        d.hold("digest", ["telegram"], f"Waiting for the daily digest at {settings.get('digest_time', '08:30')}.")

    if "telegram" in d.channels and not data.get("incident"):
        from navig.notify.router import _alert_resolution

        if _alert_resolution(type_key, title, body, data)[1]:
            d.hold("acknowledged", ["telegram"], "You already acknowledged or snoozed this alert.")
    return d


# ── the delivery record on a Feed row ────────────────────────────────────────

OUTCOMES = ("accepted", "failed", "suppressed", "unknown", "not_routed")
#: ``detail`` values the senders return with ok=True although nothing was sent.
_NOT_SENT = frozenset({"duplicate collapsed", "resolved"})


def telegram_record(
    d: Decision, results: list[dict[str, Any]], got: Any = None, *, silent: bool = False
) -> dict[str, Any]:
    """``data["_tg"]``: what happened to the Telegram copy, and why."""
    rec: dict[str, Any] = {"steps": d.steps}
    if "telegram" in d.held:
        return {**rec, "outcome": "suppressed", "rule": d.held["telegram"]}
    row = next((r for r in results if r["channel"] == "telegram"), None)
    if row is None:
        return {**rec, "outcome": "not_routed", "rule": "channel"}
    detail = str(row.get("detail") or "")
    if row["ok"] and detail in _NOT_SENT:
        rec.update(outcome="suppressed", rule="duplicate")
    elif row["ok"]:
        rec.update(outcome="accepted", rule="", silent=silent)
    elif got is not None and got.unknown:
        rec.update(outcome="unknown", rule="timeout")
    else:
        rec.update(outcome="failed", rule="telegram")
    rec["detail"] = detail
    last = got.last if got is not None else None
    if last:
        rec.update(chat_id=last["chat_id"], message_id=last["message_id"])
        if last.get("date"):
            rec["sent_at"] = last["date"]
        if len(got.messages) > 1:
            # A photo plus its text, a long card in parts: deleting the row takes them all.
            rec["messages"] = [
                {"chat_id": m["chat_id"], "message_id": m["message_id"], "sent_at": m.get("date")}
                for m in got.messages
            ]
        if got.fallback:
            rec["fallback"] = True
    return rec


def outcome_of(data: dict[str, Any]) -> tuple[str, str]:
    """``(outcome, reason)`` for a Feed row, including rows older than ``_tg``."""
    rec = data.get("_tg")
    if isinstance(rec, dict) and rec.get("outcome") in OUTCOMES:
        return rec["outcome"], str(rec.get("rule") or rec.get("detail") or "")
    if data.get("skipped") == "master_off":
        return "suppressed", "master"
    delivered = data.get("delivered")
    if not isinstance(delivered, list):
        return "unknown", "no_record"
    for r in delivered:
        if isinstance(r, dict) and r.get("channel") == "telegram":
            # Old rows wrote ok=True for a collapsed or resolved copy too; there is no
            # way to tell now, and Telegram accepting it is the overwhelmingly common case.
            return ("accepted", "") if r.get("ok") else ("failed", "telegram")
    return "not_routed", "channel"
