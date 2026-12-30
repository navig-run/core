"""Delivery gate: can this install keep a "we watch your site" promise right now?

A monitoring service that is configured but not running, or running with an alert that reaches
nobody, looks fine until the day a site goes down. This asks the five questions that decide it,
and names the fix for each "no". It reads and changes nothing, and sends no message.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # "pass" | "warn" | "fail"
    detail: str
    fix: str = ""


def _daemon() -> Check:
    from navig.commands.doctor import _health_answers
    from navig.gateway_client import gateway_live_defaults

    port = gateway_live_defaults()[0]
    name = "gateway running"
    if _health_answers(port):
        return Check(name, "pass", f"answers /health on 127.0.0.1:{port}")
    return Check(name, "fail", f"no answer on 127.0.0.1:{port}, so nothing is polled", "navig gateway start")


def _alert_route() -> Check:
    """Site probes raise ``system_alert``; the deck alone does not reach a person."""
    from navig.notify import health, prefs

    name = "alert reaches a person"
    fix = "navig notify route test system_alert   (and switch a channel on for System alerts)"
    channels = [c for c in prefs.enabled_channels("system_alert") if c != "deck"]
    if not channels:
        return Check(name, "fail", "system_alert is shown in the app only", fix)
    records = health.snapshot()
    delivered = [c for c in channels if records.get(c, {}).get("ok")]
    if delivered:
        return Check(name, "pass", f"last delivery succeeded on {', '.join(delivered)}")
    failing = [c for c in channels if c in records]
    if len(failing) == len(channels):
        reasons = "; ".join(f"{c}: {records[c].get('detail') or 'failed'}" for c in failing)
        return Check(name, "fail", f"every routed channel failed last time ({reasons})", fix)
    return Check(name, "warn", f"routed to {', '.join(channels)}, but no delivery is recorded yet", fix)


def _probes(min_sites: int, max_seconds: int) -> list[Check]:
    from navig.config import ConfigManager
    from navig.core.coerce import coerce_bool
    from navig.notify.monitors.site_probe import DEFAULT_POLL_S, _targets_from

    monitors = (ConfigManager().global_config or {}).get("monitors") or {}
    cfg = monitors.get("site_probes") or {}
    enabled = coerce_bool(cfg.get("enabled"), default=False)
    try:
        poll = float(cfg.get("poll_seconds") or DEFAULT_POLL_S)
    except (TypeError, ValueError):
        poll = DEFAULT_POLL_S
    # Counted the way the monitor reads them: entries it would drop do not count.
    targets = _targets_from(cfg.get("urls"))
    # A site with its own, slower interval is a deliberate choice, but it does not cover an outage.
    slow = [t for t in targets if t.poll_s is not None and t.poll_s > max_seconds]
    labels = [t.label for t in targets if t not in slow]
    seen = ", ".join([*labels, *(f"{t.label} (every {t.poll_s:g} s, not counted)" for t in slow)])
    return [
        Check(
            "site probes on",
            "pass" if enabled else "fail",
            "monitors.site_probes.enabled" + (" is true" if enabled else " is not true"),
            "navig config set monitors.site_probes.enabled true",
        ),
        Check(
            f"probed every {max_seconds} s or faster",
            "pass" if poll <= max_seconds else "fail",
            f"every {poll:g} s",
            f"navig config set monitors.site_probes.poll_seconds {max_seconds}",
        ),
        Check(
            f"at least {min_sites} site(s) probed",
            "pass" if len(labels) >= min_sites else "fail",
            seen or "none configured",
            "add each covered site to monitors.site_probes.urls",
        ),
    ]


def run_checks(*, min_sites: int = 1, max_seconds: int = 300) -> list[Check]:
    return [_daemon(), _alert_route(), *_probes(min_sites, max_seconds)]
