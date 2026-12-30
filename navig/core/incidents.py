"""Durable record of the self-healing events that precede a silent outage.

The config/identity layer now recovers from things that used to be catastrophic: a
refused config wipe, a load that fell back to the last known-good cache, a deck.api_key
restored from the vault mirror. Each of those is *survivable* — and each is also a
symptom of something that went wrong and will likely go wrong again.

Today they exist only as log lines in a file nobody reads. A daemon that quietly heals
itself at 3am and never tells anyone is how a bot ends up 100% deaf with every light
green: the whole point of the fixes above is defeated if the operator cannot SEE that
they fired.

So each event is appended to ``<config_dir>/perf/config_incidents.jsonl`` through the
existing :func:`navig.core.yaml_io.log_shadow_anomaly` seam (append-only JSONL, never
raises), and ``navig doctor`` reads them back under "Config Health".

Recording must never break the code path it observes — a health note is not worth an
outage — so every function here swallows its own failures.

**This file has writers outside Python.** The Rust desktop apps (Anchor and Echo) append
to the same JSONL through ``packages/shared-desktop/src/jsonstore.rs``, reusing the
``store_read_failed`` / ``store_write_refused`` ids below — a rescue in a desktop store
has to reach ``navig doctor`` too, not just a toast the operator dismissed. So the record
shape (``{"ts", "event", "data"}``), the log filename, and those two ids are a
**cross-language contract**: changing any of them here silently orphans the desktop
writers, and nothing errors — the reader is per-line tolerant, so mismatched entries just
stop appearing. Two consequences worth knowing: entries arrive from three processes
concurrently (so each writer must emit a line in ONE write), and a new id added here is
rendered for desktop events only once it exists in :data:`DESCRIPTIONS`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

LOG_NAME = "config_incidents"

# Event identifiers. Keep these stable — `navig doctor` renders them by name.
WIPE_REFUSED = "config_wipe_refused"
LOAD_FAILED = "config_load_failed"
RECOVERED_FROM_CACHE = "config_recovered_from_cache"
DECK_KEY_RESTORED = "deck_key_restored"
DECK_KEY_REIDENTIFIED = "deck_key_reidentified"
DECK_KEY_UNPERSISTED = "deck_key_unpersisted"
SPACE_MANIFEST_UNREADABLE = "space_manifest_unreadable"
ACTIVE_SPACE_UNREADABLE = "active_space_unreadable"
FTS_INDEX_REPAIRED = "fts_index_repaired"
FTS_INDEX_UNREPAIRABLE = "fts_index_unrepairable"
WEBHOOK_TENANT_HEALED = "webhook_tenant_healed"
WEBHOOK_SECRET_MINTED = "webhook_secret_minted"
STORE_WRITE_REFUSED = "store_write_refused"
STORE_READ_FAILED = "store_read_failed"
STORE_WRITE_FAILED = "store_write_failed"
APPROVAL_EXPIRED = "approval_expired"
APPROVAL_ANSWERED_TOO_LATE = "approval_answered_too_late"
BROKER_REGISTER_FAILED = "broker_register_failed"
DAEMON_DIED_UNGRACEFULLY = "daemon_died_ungracefully"
DAEMON_ORPHAN_SHAPED = "daemon_orphan_shaped"
SHARED_KEY_ROLLBACK_FAILED = "shared_key_rollback_failed"
OS_REMOTE_BUDGET = "os_remote_budget"
DECIDER_AUTH_FAILED = "decider_auth_failed"
DECIDER_BUDGET = "decider_budget"
RECALL_INGEST_FAILING = "recall_ingest_failing"
BRAIN_OWNERSHIP_REFUSED = "brain_ownership_refused"
KNOWLEDGE_DB_LEGACY_READ = "knowledge_db_legacy_read"
KNOWLEDGE_DB_RETIRE_FAILED = "knowledge_db_retire_failed"
RETENTION_SWEPT = "retention_swept"
# Upper-case on purpose: navig-browser recorded it under this literal before it had a
# constant, and entries already in the log must keep rendering.
PROFILE_PORT_REALLOCATED = "PROFILE_PORT_REALLOCATED"
GATEWAY_STORAGE_MIGRATED = "gateway_storage_migrated"

# Human-readable, operator-facing summaries (doctor prints these, not the raw ids).
DESCRIPTIONS: dict[str, str] = {
    WIPE_REFUSED: "a save tried to write an EMPTY config over your settings — refused",
    APPROVAL_EXPIRED: (
        "an approval request timed out with no answer — the action was auto-decided "
        "and, before this, nobody outside the terminal was told"
    ),
    APPROVAL_ANSWERED_TOO_LATE: (
        "you answered an approval that had already expired or been resolved (a later "
        "tap, or the waiting turn ended) — your decision was not applied. Re-run the "
        "action if it is still needed, or raise approval.timeout_seconds"
    ),
    BROKER_REGISTER_FAILED: (
        "the broker never learned this daemon's address, so the Mini App resolves to "
        "whatever was registered LAST — typically a dead tunnel from a previous session"
    ),
    SHARED_KEY_ROLLBACK_FAILED: (
        "a failed `navig connect add` could NOT put the previous provider key back — "
        "`navig ai` may now be using an unverified key. Set the key again, or re-run "
        "`navig connect add`"
    ),
    DAEMON_DIED_UNGRACEFULLY: (
        "the daemon died WITHOUT shutting down — no stop was issued and its pid file was "
        "left behind. If the scheduled task relaunched it the bot was deaf for a few "
        "minutes; check what else ran at that moment"
    ),
    DAEMON_ORPHAN_SHAPED: (
        "the daemon has NO living parent (it was launched detached, or its launcher "
        "exited) — the shape an orphan-reaping process sweep kills, as one did twice on "
        "2026-09-14. Relaunch it through the scheduled task: navig service restart"
    ),
    LOAD_FAILED: "config.yaml could not be read",
    RECOVERED_FROM_CACHE: "config was recovered from the last known-good cache",
    DECK_KEY_RESTORED: "deck.api_key was restored from the vault (config had lost it)",
    DECK_KEY_REIDENTIFIED: (
        "a NEW deck.api_key was minted over a used config (no vault mirror to restore) — "
        "the install was RE-IDENTIFIED; check for a config wipe"
    ),
    DECK_KEY_UNPERSISTED: (
        "deck.api_key could not be saved to config NOR mirrored in the vault — it lives "
        "only in the running daemon, and the next start mints a new key (a new "
        "Lighthouse identity). Make config.yaml writable or unlock the vault, then restart"
    ),
    SPACE_MANIFEST_UNREADABLE: (
        "a space manifest could not be parsed — that space is running with EMPTY "
        "settings (no name, no pinned apps, and its finance BOOK falls back to personal)"
    ),
    ACTIVE_SPACE_UNREADABLE: (
        "the file recording which space is active could not be read — the agent fell "
        "back to another directory, so it may be reading and writing in the WRONG space"
    ),
    FTS_INDEX_REPAIRED: (
        "a search index was rebuilt after its unsafe sync triggers were corrected — "
        "results before this may have been stale, and editing the same record twice "
        "could have failed"
    ),
    FTS_INDEX_UNREPAIRABLE: (
        "a search index could NOT be rebuilt — full-text search for that store falls "
        "back to a plain LIKE match until it is repaired"
    ),
    WEBHOOK_SECRET_MINTED: (
        "the Telegram webhook was configured with no secret, so nothing proved an update "
        "came from Telegram — a secret was generated, saved as telegram.webhook_secret "
        "and registered with Telegram"
    ),
    WEBHOOK_TENANT_HEALED: (
        "the Telegram webhook was pointing at a DEAD lighthouse tenant (deck.api_key "
        "had been rotated) — every inbound message was being queued at the edge and "
        "never delivered, with every light green. Re-pointed at the live tenant"
    ),
    STORE_WRITE_REFUSED: (
        "a store could not be READ, so a save that would have replaced it with an "
        "incomplete set was refused — your data is intact, but that store is not "
        "accepting changes until the file is fixed or moved"
    ),
    STORE_WRITE_FAILED: (
        "an append to an audit/ledger store FAILED — the operation itself happened, "
        "but there is no record of it, so `navig undo` and `navig insights` cannot "
        "see it and the history is missing a line rather than showing a gap"
    ),
    STORE_READ_FAILED: (
        "a store could not be READ, so whatever runs on it is running on an EMPTY "
        "set — the daemon does not error, it simply matches nothing, which looks "
        "exactly like having nothing configured"
    ),
    OS_REMOTE_BUDGET: (
        "remote NAVIG OS used up today's message budget, so new phone/browser sessions "
        "are refused until tomorrow (UTC) — raise os.remote.daily_msg_budget if you "
        "expect this much use; your Cloudflare free tier is what it protects"
    ),
    DECIDER_AUTH_FAILED: (
        "Cloudflare refused the decision model (Clef), so every decision fell back to the "
        "previous method. HTTP 401 means the credential is expired or revoked (an OAuth "
        "login whose refresh failed); HTTP 403 means it has no Workers AI permission. "
        "`navig decider status` shows which. Re-run `navig lighthouse login`, or fix your "
        "API token ('Workers AI: Read'), then `navig decider test`"
    ),
    DECIDER_BUDGET: (
        "the decision model (Clef) reached today's call cap, so decisions use the previous "
        "method until tomorrow (UTC) — raise decide.daily_cap if you expect this much use; "
        "your Cloudflare free tier is what it protects"
    ),
    RECALL_INGEST_FAILING: (
        "Recall's background reading (monitor recall_ingest) failed several passes in a row, "
        "so new conversations are not reaching the bank — run navig recall ingest to see the "
        "error, and navig recall sources --errors for the sources it could not read"
    ),
    BRAIN_OWNERSHIP_REFUSED: (
        "a singleton service (daemon, gateway, Telegram or the scheduler) or a Telegram "
        "delivery mode was REFUSED because this machine is not the Brain — two machines "
        "answering as one NAVIG is the split brain this prevents. Run navig brain status; "
        "if this machine should own it, navig brain takeover --from <owner> --reason <why>"
    ),
    KNOWLEDGE_DB_LEGACY_READ: (
        "the knowledge base is being READ from a LEGACY copy while the canonical database "
        "does not exist — rows written on another surface are invisible to it, so the "
        "Knowledge view can look empty. Run `navig db local migrate --dry-run`, then "
        "`navig db local migrate`, to move the populated copy onto the canonical path"
    ),
    KNOWLEDGE_DB_RETIRE_FAILED: (
        "a knowledge.db copy was installed at the canonical path, but the LEGACY source "
        "could not be retired (most likely a running service holds it) — writes to the old "
        "file will not reach the canonical database until it is moved. Stop NAVIG "
        "(`navig service stop`) and re-run `navig db local migrate`"
    ),
    RETENTION_SWEPT: (
        "the retention sweep moved stale local records into the trash, or old audit events "
        "into a compressed archive — nothing was lost; recover anything you still need from "
        "the reported location"
    ),
    PROFILE_PORT_REALLOCATED: (
        "a browser profile's debug port had been reserved by the OS, so the profile was "
        "moved to a free port — its login is kept; update anything that pinned the old port"
    ),
    GATEWAY_STORAGE_MIGRATED: (
        "gateway state (sessions, pending events, queued tasks, mesh peers) was COPIED from "
        "the old default location into this install's storage_dir — an upgrade that moved "
        "the default would otherwise have left it behind, invisible. Nothing was moved or "
        "deleted: both copies still exist, and a `.migrated_from_legacy` marker next to the "
        "new files records where they came from"
    ),
}


def is_routine(event: str, data: dict[str, Any] | None = None) -> bool:
    """Is this housekeeping that went as planned, rather than something being rescued?

    The retention sweep records itself so moved files can be traced, but a daemon boots often
    and a sweep that worked is not a symptom. One that could not move a file still is.
    """
    return event == RETENTION_SWEPT and not (data or {}).get("failed")


# Optional push sink. The gateway's config-incident reporter registers here so a recorded
# incident can ALSO fan out as a proactive notification — turning Config Health from a
# doctor PULL into a PUSH. Unset (None) on the CLI and in tests, where record() just writes
# the log. See navig/notify/producers/config_incidents.py.
_notify_hook: "Callable[[str, dict[str, Any]], None] | None" = None


def set_notify_hook(hook: "Callable[[str, dict[str, Any]], None] | None") -> None:
    """Register (or clear with ``None``) the push sink for recorded incidents."""
    global _notify_hook
    _notify_hook = hook


def record(event: str, **data: Any) -> None:
    """Append *event* to the incident log, and push it if a sink is registered.

    Never raises — an observation must never break the thing it observes, so BOTH the log
    write and the optional push are independently best-effort.
    """
    try:
        from navig.core.yaml_io import log_shadow_anomaly

        log_shadow_anomaly(LOG_NAME, event, data)
    except Exception:  # noqa: BLE001 — an observation must never break the observed
        pass

    hook = _notify_hook
    if hook is not None:
        try:
            hook(event, dict(data))
        except Exception:  # noqa: BLE001 — a push must never break record()
            pass


def _log_path():
    from navig.platform.paths import config_dir

    return config_dir() / "perf" / f"{LOG_NAME}.jsonl"


def recent(
    limit: int = 5,
    *,
    max_age_days: float | None = 30.0,
    strict: bool = False,
    include_routine: bool = True,
) -> list[dict[str, Any]]:
    """The most recent incidents, newest first. Empty on any failure (never raises).

    ``strict=True`` re-raises a failure to read the log instead: a health check must be
    able to tell "no incidents" from "I could not read the incident log".

    ``include_routine=False`` drops :func:`is_routine` entries BEFORE the limit is applied, so
    a few cleanups cannot push a real rescue off the end of the list.

    Older entries are ignored by default: a wipe that was refused two months ago is
    history, not an open problem, and a doctor row that never goes green again is a row
    people learn to skip past.
    """
    try:
        path = _log_path()
        if not path.exists():
            return []
        cutoff = 0.0 if max_age_days is None else time.time() - max_age_days * 86400
        out: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a torn last line — skip it, never fail the health check
            if not isinstance(entry, dict) or float(entry.get("ts") or 0) < cutoff:
                continue
            if not include_routine and is_routine(str(entry.get("event")), entry.get("data")):
                continue
            out.append(entry)
        out.sort(key=lambda e: float(e.get("ts") or 0), reverse=True)
        return out[:limit]
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return []


def summarize(event: str, data: dict[str, Any] | None = None) -> str:
    """The operator-facing text for one incident, WITH its facts — no timestamp.

    This is the one renderer. ``describe()`` stamps it for `doctor`; the
    `config_incidents` producer pushes it to Telegram. It used to be two: the
    push rendered ``DESCRIPTIONS[event]`` alone, so the phone said "the daemon
    died — check what else ran at that moment" while the last heartbeat, the
    commands just before, and a corrupt file's backup path all stayed in the
    JSONL for a `doctor` run that might come a day later.
    """
    text = DESCRIPTIONS.get(event, event)
    # Several stores share STORE_WRITE_REFUSED, so the description alone leaves the
    # operator with a problem and no address. Name the file they have to fix.
    if isinstance(data, dict):
        target = data.get("path") or data.get("store")
        if target:
            text = f"{text} [{target}]"
        # …and when the unreadable bytes were quarantined, name THAT too. Five
        # different producers copy a damaged file to ``<name>.corrupt`` before
        # falling back to defaults, and that copy is the entire recovery path — the
        # operator cannot restore what they do not know exists. `doctor` used to
        # surface it for exactly one hardcoded filename (config.yaml.corrupt); any
        # producer that passes ``backup`` now gets it for free.
        # A port move names which profile moved and where — the description alone
        # cannot say which pinned port just went stale.
        if data.get("profile") and data.get("old_port") and data.get("new_port"):
            text = (f"{text} [{data['profile']}: port {data['old_port']} → "
                    f"{data['new_port']}]")
        backup = data.get("backup")
        if backup:
            text = f"{text} — original preserved at {backup}"
        # A daemon death names what ran around it: the one fact an investigation
        # starts from, and the one nothing wrote down on 2026-09-14.
        # …and WHEN: the last heartbeat is the one timestamp that belongs to the
        # death rather than to its detection.
        alive = data.get("last_seen_alive")
        if isinstance(alive, str) and len(alive) >= 19:
            text = f"{text} (last alive {alive[11:19]}Z)"
        nearby = data.get("nearby_commands")
        if isinstance(nearby, list) and nearby:
            bits = []
            for c in nearby[:4]:
                if not isinstance(c, dict):
                    continue
                who = f" ({c['session']})" if c.get("session") else ""
                when = str(c.get("at") or "")[11:19]
                bits.append(f"{c.get('command') or '?'}{who} @ {when}Z")
            if bits:
                text = f"{text}. navig commands just before: " + " · ".join(bits)
    return text


def describe(entry: dict[str, Any]) -> str:
    """A one-line, operator-facing rendering of one logged incident (stamped)."""
    event = str(entry.get("event") or "?")
    data = entry.get("data")
    text = summarize(event, data if isinstance(data, dict) else None)
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(entry.get("ts") or 0)))
    except Exception:  # noqa: BLE001
        stamp = "?"
    return f"{stamp} — {text}"
