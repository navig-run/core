"""One incident per host and reporter: a single card that updates, not a stream of alerts.

A watcher that re-sends its whole failure line whenever a counter in it moves gives every
line different words, so deduplicating on words let hundreds through for five restarting
services. An incident is identified by what it is about — space, host, reporter — and by
which child checks are failing; counters, order, timestamps and wording are only details.

* **Opening** pushes once, through the ordinary router (master switch, matrix, quiet
  hours and every other channel apply).
* **A new failing check** or a higher priority pushes again. Counters and partial
  recoveries edit the same message, at most once every :data:`EDIT_EVERY_S`.
* **Acknowledged** means a person has seen it. **Snoozed** is a duration: silent until
  then, one reminder afterwards if it is still failing. Neither claims a repair.
* **Recovered** needs a healthy report from the reporter. An old-style watcher that never
  sends one does not get a recovery invented for it: after :data:`LEGACY_GAP_S` of
  silence its next report opens a new incident and the old one is marked ``expired``.

State is one row in ``notify.db``. The decision is taken inside an immediate transaction,
so two workers that see the same report open one incident and send one message; the send
itself happens outside it, claimed by ``push_state``.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("navig.notify.incidents")

#: The least time between two edits of one card.
EDIT_EVERY_S = 600.0
#: Silence after which a reporter that never says "healthy" is assumed to describe a new
#: episode. A watcher that only speaks on change goes quiet exactly when things settle.
LEGACY_GAP_S = 6 * 3600.0
#: A check that fails again this soon after clearing is flapping, not news.
FLAP_S = 3600.0
#: A push someone claimed but never settled (the process died) may be taken over.
_CLAIM_S = 120.0
_RETRY_S = 300.0
_LOG_MAX = 100
_KEEP_CLOSED = 200
_RANK = {"low": 0, "normal": 1, "high": 2, "critical": 3}


@dataclass(frozen=True)
class Check:
    """One child check. ``kind``: restarting | failed | check; ``detail`` is display only."""

    name: str
    kind: str = "check"
    detail: str = ""


# ── reading an old-style watcher line ────────────────────────────────────────

_TITLE = re.compile(r"^(\S.{0,60}?) (unhealthy|checks)$")
_WORD = re.compile(r"[a-z0-9][\w@:/-]*(?:\.[\w@:/-]+)*")
#: One of these among bare names means somebody wrote a sentence.
_PROSE = frozenset("a an and are at by for from has have in is it not of on or the to was with".split())
_UNIT = re.compile(r"^(.+?\.(?:service|timer|socket|mount|target|path))(?:\((.*)\))?$")
_STATUS = re.compile(r"^(.*?)\s+(failed|overdue \d+\s*min|no response|down|stale|missing)$")


def _split(text: str, seps: str) -> list[str] | None:
    """Split on *seps* outside parentheses; None when they do not balance."""
    parts, depth, cur = [], 0, ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
        if depth == 0 and ch in seps:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return None if depth else [p.strip() for p in parts if p.strip()]


def parse_legacy(title: str, body: str) -> dict[str, Any] | None:
    """``{host, reporter, checks, legacy}`` for a watcher's failure line, else None.

    Structural on purpose: the title must be ``<host> unhealthy`` / ``<host> checks`` and
    every token must have the expected shape. Prose returns None and is delivered as is.
    """
    m = _TITLE.match((title or "").strip().lstrip("🚨").strip())
    text = (body or "").strip()
    if not m or not text or "\n" in text:
        return None
    host, reporter = m.group(1), "health" if m.group(2) == "unhealthy" else "checks"
    checks: list[Check] = []
    if reporter == "checks":
        for part in _split(text, ";") or []:
            s = _STATUS.match(part)
            if s:
                checks.append(Check(s.group(1), "check", s.group(2)))
            elif ":" in part:
                name, _, detail = part.partition(":")
                checks.append(Check(name.strip(), "check", detail.strip()))
            else:
                return None
    else:
        tokens = _split(text, " ") or []
        plain = [t for t in tokens if "(" not in t]
        if any(not _WORD.fullmatch(t) or t in _PROSE for t in plain):
            return None  # a sentence, not a list of names
        for token in tokens:
            name, _, args = token.partition("(")
            if not args:
                checks.append(Check(name))
                continue
            kind = "restarting" if "restart" in name else "failed" if "failed" in name else "check"
            units = [_UNIT.match(a) for a in _split(args[:-1], ", ") or []]
            if units and all(units):
                checks.extend(Check(u.group(1), kind, u.group(2) or "") for u in units if u)
            else:
                checks.append(Check(name, "check", args[:-1]))
    if not checks:
        return None
    return {"host": host, "reporter": reporter, "checks": checks, "legacy": True}


# ── storage ──────────────────────────────────────────────────────────────────


def _conn():
    from navig.notify import store

    store.init_db()
    return store.conn()


def _public(row: Any) -> dict[str, Any]:
    checks = json.loads(row["checks"] or "{}")
    return {
        "id": row["id"],
        "host": row["host"],
        "reporter": row["reporter"],
        "state": row["state"],
        "priority": row["priority"],
        "reports": row["reports"],
        "opened_at": row["opened_at"],
        "last_seen_at": row["last_seen_at"],
        "recovered_at": row["recovered_at"],
        "acknowledged_at": row["acknowledged_at"],
        # A snooze that ran out is no snooze, even before the next tick clears it.
        "snoozed_until": row["snoozed_until"] if (row["snoozed_until"] or 0) > time.time() else None,
        "feed_id": row["feed_id"],
        "checks": [{"name": n, **c} for n, c in checks.items()],
        "log": json.loads(row["log"] or "[]"),
    }


def get(incident_id: str) -> dict[str, Any] | None:
    r = _conn().execute("SELECT * FROM notify_incidents WHERE id = ?", (incident_id,)).fetchone()
    return _public(r) if r else None


def recent(limit: int = 30) -> list[dict[str, Any]]:
    """Open incidents first, then the latest closed ones."""
    rows = _conn().execute(
        "SELECT * FROM notify_incidents ORDER BY state = 'firing' DESC, last_seen_at DESC LIMIT ?",
        (max(1, min(int(limit), 200)),),
    ).fetchall()
    return [{**_public(r), "headline": headline(_public(r))} for r in rows]


def _set(incident_id: str, **cols: Any) -> bool:
    c = _conn()
    names = ", ".join(f"{k} = ?" for k in cols)
    with c:
        cur = c.execute(
            f"UPDATE notify_incidents SET {names} WHERE id = ?",  # noqa: S608 — fixed column names
            (*cols.values(), incident_id),
        )
    return cur.rowcount == 1


# ── words ────────────────────────────────────────────────────────────────────


def _t(key: str, **fields: Any) -> str:
    from navig.core import i18n

    return i18n.t(f"tg.incident.{key}", **fields)


def _n(key: str, n: int) -> str:
    from navig.core import i18n

    return i18n.t_n(f"tg.incident.{key}", n)


def _clock(ts: float, ref: float | None = None) -> str:
    from navig.notify import clock

    at = clock.local_now(ts)
    same_day = at.date() == clock.local_now(ref if ref is not None else time.time()).date()
    return at.strftime("%H:%M" if same_day else "%d %b %H:%M")


def duration(seconds: float) -> str:
    """``3 h 12 min`` — the unit letters are the same in every shipped language."""
    minutes = max(1, int(seconds // 60))
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [_t(k, n=v) for k, v in (("d", days), ("h", hours), ("min", mins)) if v]
    return " ".join(parts[:2])


def failing(inc: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in inc["checks"] if c["state"] == "failing"]


def headline(inc: dict[str, Any]) -> str:
    """``Outpost · 5 services restarting`` — one outcome, no counters."""
    host = inc["host"]
    if inc["state"] == "recovered":
        return _t("recovered", host=host)
    bad = failing(inc)
    if not bad:
        return host
    if len(bad) == 1:
        c = bad[0]
        return f"{host} · {_t('one_' + c['kind'], name=c['name'])}"
    lead, group = _lead(bad)
    return f"{host} · {_n('n_' + lead, len(group))}"


def _lead(bad: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    groups = {k: [c for c in bad if c["kind"] == k] for k in ("restarting", "failed", "check")}
    lead = max(groups, key=lambda k: len(groups[k]))  # ties keep this order
    return lead, groups[lead]


def summary(inc: dict[str, Any], *, new: list[str] | None = None, now: float | None = None) -> str:
    """The lines under the headline, plain text."""
    now = time.time() if now is None else now
    if inc["state"] == "recovered":
        took = duration((inc["recovered_at"] or now) - inc["opened_at"])
        return _n("all_ok", len(inc["checks"])) + " · " + _t("lasted", time=took)
    lines = []
    if new:
        lines.append(_t("new_failure", names=", ".join(new[:3]) + (f" +{len(new) - 3}" if len(new) > 3 else "")))
    bad = failing(inc)
    facts = []
    if len(bad) > 1:
        rest = len(bad) - len(_lead(bad)[1])
        if rest:
            facts.append(_n("others", rest))
    ok = len(inc["checks"]) - len(bad)
    if ok:
        facts.append(_n("cleared", ok))
    facts.append(_t("first_seen", time=_clock(inc["opened_at"], now)))
    lines.append(" · ".join(facts))
    if len(bad) > 1 and len(bad) <= 3:
        lines.append(", ".join(c["name"] for c in bad))
    if inc["acknowledged_at"]:
        lines.append(_t("seen_at", time=_clock(inc["acknowledged_at"], now)))
    if (inc["snoozed_until"] or 0) > now:
        lines.append(_t("snoozed_until", time=_clock(inc["snoozed_until"], now)))
    return "\n".join(lines)


def _html(inc: dict[str, Any], *, new: list[str] | None = None, now: float | None = None) -> str:
    from html import escape

    glyph = "✅" if inc["state"] == "recovered" else "🚨"
    return f"{glyph} <b>{escape(headline(inc))}</b>\n\n{escape(summary(inc, new=new, now=now))}"


# ── observing ────────────────────────────────────────────────────────────────


def _key(space: str, host: str, reporter: str) -> str:
    return "/".join(p.strip().casefold() for p in (space, host, reporter))


async def observe(
    *,
    host: str,
    checks: list[Check],
    reporter: str = "health",
    space: str = "",
    healthy: bool = False,
    priority: str = "normal",
    legacy: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Take one complete report from *reporter* about *host*.

    ``checks`` is everything failing right now; a check that is no longer in it has
    cleared. ``healthy=True`` (with no checks) is the only thing that recovers the
    incident. Returns the incident plus ``delivery``: ``sent | edited | quiet | held |
    failed | healthy | stale``.
    """
    if not healthy and not checks:
        raise ValueError("a failing report needs at least one check")
    if healthy and checks:
        raise ValueError("a healthy report carries no failing checks")
    if priority not in _RANK:
        raise ValueError(f"unknown priority: {priority}")
    now = time.time() if now is None else now
    ident, plan, new = _decide(
        _key(space, host, reporter), host, reporter, checks, healthy, priority, legacy, now
    )
    if ident is None:
        return {"id": None, "state": "healthy", "delivery": plan}
    delivery = await _carry_out(ident, plan, new, now)
    return {**(get(ident) or {}), "delivery": delivery}


def _decide(ikey, host, reporter, checks, healthy, priority, legacy, now):
    """The transaction: ``(incident id, plan, new check names)``."""
    from navig.notify import store
    from navig.storage.tx_helpers import begin_immediate

    c = _conn()
    with begin_immediate(c):
        row = c.execute(
            "SELECT * FROM notify_incidents WHERE ikey = ? AND state = 'firing'", (ikey,)
        ).fetchone()
        if row is not None and legacy and now - row["last_seen_at"] > LEGACY_GAP_S:
            c.execute(
                "UPDATE notify_incidents SET state = 'expired', push_state = '' WHERE id = ?", (row["id"],)
            )
            row = None
        if row is None and healthy:
            return None, "healthy", []
        if row is None:
            ident = store.new_id()
            state = {
                k.name: {"kind": k.kind, "detail": k.detail, "state": "failing", "since": now, "announced": True}
                for k in checks
            }
            c.execute(
                "INSERT INTO notify_incidents (id, ikey, host, reporter, state, priority, checks, log, "
                "reports, opened_at, last_seen_at, push, push_state, push_at) "
                "VALUES (?, ?, ?, ?, 'firing', ?, ?, ?, 1, ?, ?, 'open', 'claimed', ?)",
                (ident, ikey, host, reporter, priority, json.dumps(state),
                 json.dumps([{"at": now, "event": "opened", "checks": [k.name for k in checks]}]),
                 now, now, now),
            )
            _prune(c)
            return ident, "push", []

        ident = row["id"]
        if now < row["last_seen_at"]:
            return ident, "stale", []  # a replayed older sample must not rewind the state
        known = json.loads(row["checks"] or "{}")
        log = json.loads(row["log"] or "[]")

        if healthy:
            for chk in known.values():
                if chk["state"] == "failing":
                    chk.update(state="ok", since=now)
            log.append({"at": now, "event": "recovered"})
            c.execute(
                "UPDATE notify_incidents SET state = 'recovered', recovered_at = ?, last_seen_at = ?, "
                "checks = ?, log = ?, push = 'recovered', push_state = 'claimed', push_at = ? WHERE id = ?",
                (now, now, json.dumps(known), json.dumps(log[-_LOG_MAX:]), now, ident),
            )
            return ident, "recover", []

        seen = {k.name: k for k in checks}
        new, back, cleared = [], [], []
        for name, chk in known.items():
            if name not in seen and chk["state"] == "failing":
                chk.update(state="ok", since=now)
                cleared.append(name)
        for name, k in seen.items():
            old = known.get(name)
            if old is None:
                known[name] = {"kind": k.kind, "detail": k.detail, "state": "failing", "since": now, "announced": True}
                new.append(name)
                continue
            if old["state"] == "ok":
                (back if now - old["since"] < FLAP_S else new).append(name)
                old.update(state="failing", since=now)
            old.update(kind=k.kind, detail=k.detail)
        for event, names in (("failing", new), ("failing again", back), ("cleared", cleared)):
            if names:
                log.append({"at": now, "event": event, "checks": names})
        rank = _RANK[priority]
        escalated = rank > _RANK.get(row["priority"], 1)
        if escalated:
            log.append({"at": now, "event": "priority", "to": priority})
        snoozed = (row["snoozed_until"] or 0) > now and priority != "critical"
        taken = row["push_state"] == "claimed" and now - row["push_at"] < _CLAIM_S
        retry = row["push_state"] in ("failed", "held", "claimed") and not taken and (
            row["push_state"] != "failed" or now - row["push_at"] >= _RETRY_S
        )
        push = (new or escalated or retry) and not snoozed and not taken
        c.execute(
            "UPDATE notify_incidents SET checks = ?, log = ?, last_seen_at = ?, reports = reports + 1, "
            "priority = ?, push = CASE WHEN ? THEN ? ELSE push END, "
            "push_state = CASE WHEN ? THEN 'claimed' WHEN ? THEN 'snoozed' ELSE push_state END, "
            "push_at = CASE WHEN ? THEN ? ELSE push_at END WHERE id = ?",
            (json.dumps(known), json.dumps(log[-_LOG_MAX:]), now,
             priority if escalated else row["priority"],
             push, "update" if row["announced"] else "open",
             push, bool(snoozed and (new or escalated)),
             push, now, ident),
        )
        if push:
            return ident, "push", new if row["announced"] else []
        return ident, "edit", []


def _prune(c: Any) -> None:
    c.execute(
        "DELETE FROM notify_incidents WHERE state != 'firing' AND id NOT IN "
        "(SELECT id FROM notify_incidents WHERE state != 'firing' ORDER BY last_seen_at DESC LIMIT ?)",
        (_KEEP_CLOSED,),
    )


# ── delivering ───────────────────────────────────────────────────────────────


async def _carry_out(ident: str, plan: str, new: list[str], now: float) -> str:
    if plan == "stale":
        return "stale"
    if plan == "push":
        return await _push(ident, new, now)
    if plan == "recover":
        return await _recover(ident, now)
    return "edited" if await _edit(ident, now) else "quiet"


async def _push(ident: str, new: list[str], now: float, *, reminder: bool = False) -> str:
    """Send the opening / new-failure / reminder message through the router."""
    from navig.notify import router
    from navig.telegram import incident_cards
    from navig.telegram import send_receipts as receipts

    row = _conn().execute("SELECT * FROM notify_incidents WHERE id = ?", (ident,)).fetchone()
    inc = _public(row)
    head, body = headline(inc), summary(inc, new=new, now=now)
    if reminder:
        body = f"{_t('still')}\n{body}"
    # A push that was held or refused keeps the Feed row it already has.
    reuse = row["feed_id"] if not row["announced"] else None
    with receipts.collect() as got:
        out = await router.get_notification_router().dispatch(
            "system_alert", head, body,
            priority=inc["priority"],
            data={"incident": ident, "host": inc["host"], "checks": [c["name"] for c in failing(inc)]},
            keyboard=incident_cards.keyboard(inc),
            dedupe_key=f"incident:{ident}:{now}",
            reuse_feed_id=reuse,
        )
    tg = out.get("telegram") or {}
    outcome = tg.get("outcome")
    cols: dict[str, Any] = {"push_at": now, "feed_id": reuse or out.get("feed_id") or row["feed_id"]}
    result = "sent"
    if outcome == "accepted":
        cols.update(announced=1, push_state="sent", edited_at=now, shown=_shown(inc))
        if got.last:
            cols.update(chat_id=got.last["chat_id"], thread_id=got.last["thread_id"], message_id=got.last["message_id"])
    elif outcome in ("failed", "unknown"):
        cols["push_state"], result = "failed", "failed"
        if outcome == "unknown":
            # It may well have arrived: count it as told rather than ring twice.
            cols.update(push_state="sent", announced=1)
            result = "unknown"
    elif outcome == "suppressed" and tg.get("rule") == "quiet_hours":
        cols["push_state"], result = "held", "held"
    else:
        # Telegram is off, paused or muted for this source: a choice, not a failure.
        cols.update(push_state="sent", announced=1)
        result = "quiet"
    _set(ident, **cols)
    return result


async def _recover(ident: str, now: float) -> str:
    from navig.notify import prefs, router

    row = _conn().execute("SELECT * FROM notify_incidents WHERE id = ?", (ident,)).fetchone()
    inc = _public(row)
    head, body = headline(inc), summary(inc, now=now)
    told = bool(row["announced"])
    if row["message_id"]:
        await _edit_message(row, _html(inc, now=now), [])
    result = "quiet"
    if told and prefs.get_settings()["recovery_notices"]:
        out = await router.get_notification_router().dispatch(
            "system_alert", f"✅ {head}", body,
            data={"incident": ident, "host": inc["host"], "recovery": True, "tidy": "status"},
            dedupe_key=f"incident:{ident}:recovered",
        )
        result = "sent" if (out.get("telegram") or {}).get("outcome") == "accepted" else "quiet"
    else:
        # Never told (it opened and cleared inside quiet hours) or not wanted: Feed only.
        await router.get_notification_router().record_only(
            "system_alert", f"✅ {head}", body, data={"incident": ident, "recovery": True}
        )
    _set(ident, push_state="", push_at=now)
    return result


def _shown(inc: dict[str, Any]) -> str:
    """What the card currently says, minus the parts that move by themselves."""
    return json.dumps(
        [headline(inc), sorted(c["name"] for c in failing(inc)), bool(inc["acknowledged_at"]), inc["snoozed_until"]]
    )


async def _edit(ident: str, now: float) -> bool:
    """Bring the card up to date if what it says changed and the last edit is old enough."""
    from navig.storage.tx_helpers import begin_immediate
    from navig.telegram import incident_cards

    c = _conn()
    with begin_immediate(c):
        row = c.execute("SELECT * FROM notify_incidents WHERE id = ?", (ident,)).fetchone()
        inc = _public(row)
        if not row["message_id"] or now - row["edited_at"] < EDIT_EVERY_S:
            return False
        if row["shown"] == _shown(inc):
            return False  # only counters moved; the detail view reads those live
        c.execute(
            "UPDATE notify_incidents SET edited_at = ?, shown = ? WHERE id = ?", (now, _shown(inc), ident)
        )
    return await _edit_message(row, _html(inc, now=now), incident_cards.keyboard(inc))


async def _edit_message(row: Any, html: str, keyboard: list) -> bool:
    import asyncio

    from navig.notify import telegram_routes

    payload = {
        "chat_id": row["chat_id"], "message_id": row["message_id"], "text": html,
        "parse_mode": "HTML", "reply_markup": {"inline_keyboard": keyboard},
    }
    try:
        res = await asyncio.to_thread(telegram_routes._call, "editMessageText", payload)
    except Exception as exc:  # noqa: BLE001 — an edit is cosmetic; the next report tries again
        logger.info("incident card edit failed: %s", type(exc).__name__)
        return False
    if res.get("ok"):
        return True
    why = str(res.get("description") or "").lower()
    if "not modified" in why:
        return True
    if "not found" in why or "can't be edited" in why:
        # The operator deleted it. The incident is still open and still in the Feed;
        # re-sending a card they threw away would be a buzz about nothing new.
        forget_message(row["id"])
    return False


def forget_message(incident_id: str) -> None:
    """The card is gone or closed: stop editing it."""
    _set(incident_id, message_id=None)


# ── the operator's side ──────────────────────────────────────────────────────


def acknowledge(incident_id: str, *, now: float | None = None) -> dict[str, Any] | None:
    """Seen. It stays open until the reporter says healthy; a new failure still arrives."""
    now = time.time() if now is None else now
    _set(incident_id, acknowledged_at=now, snoozed_until=None)
    return get(incident_id)


def snooze(incident_id: str, *, minutes: int = 60, now: float | None = None) -> dict[str, Any] | None:
    """Silent for *minutes*; critical alerts excepted. 0 ends the snooze."""
    if isinstance(minutes, bool) or not 0 <= int(minutes) <= 10080:
        raise ValueError("snooze is 0 to 10080 minutes")
    now = time.time() if now is None else now
    until = now + int(minutes) * 60 if minutes else None
    _set(incident_id, snoozed_until=until)
    return get(incident_id)


async def refresh_card(incident_id: str) -> bool:
    """Redraw the Telegram card now: a person pressed something and is looking."""
    from navig.telegram import incident_cards

    row = _conn().execute("SELECT * FROM notify_incidents WHERE id = ?", (incident_id,)).fetchone()
    if row is None or not row["message_id"]:
        return False
    inc = _public(row)
    now = time.time()
    _set(incident_id, edited_at=now, shown=_shown(inc))
    return await _edit_message(row, _html(inc, now=now), incident_cards.keyboard(inc))


async def tick(now: float | None = None) -> int:
    """Send what was waiting: a push quiet hours held, a failed one, an ended snooze."""
    from navig.notify import clock, prefs
    from navig.storage.tx_helpers import begin_immediate

    now = time.time() if now is None else now
    quiet = clock.quiet_active(prefs.get_settings())
    todo: list[tuple[str, bool]] = []
    c = _conn()
    if not c.execute("SELECT 1 FROM notify_incidents WHERE state = 'firing' LIMIT 1").fetchone():
        return 0
    with begin_immediate(c):
        for row in c.execute("SELECT * FROM notify_incidents WHERE state = 'firing'").fetchall():
            until = row["snoozed_until"] or 0
            if until > now:
                continue
            age = now - row["push_at"]
            due = (
                (row["push_state"] == "held" and not quiet)
                or (row["push_state"] == "failed" and age >= _RETRY_S)
                or (row["push_state"] == "claimed" and age >= _CLAIM_S)
                or (until and not quiet)
            )
            if not due:
                continue
            c.execute(
                "UPDATE notify_incidents SET push_state = 'claimed', push_at = ?, snoozed_until = NULL "
                "WHERE id = ?", (now, row["id"]),
            )
            todo.append((row["id"], bool(until)))
    for ident, reminder in todo:
        await _push(ident, [], now, reminder=reminder)
    # A change that came too soon after the last edit is shown once the pace allows it.
    for row in c.execute(
        "SELECT id FROM notify_incidents WHERE state = 'firing' AND message_id IS NOT NULL"
    ).fetchall():
        await _edit(row["id"], now)
    return len(todo)
