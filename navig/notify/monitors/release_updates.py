"""Release updates — once a day, ask this install's update channel whether NAVIG is behind.

Until this existed nothing on the outpost brain ever noticed a new release: it ran whatever
wheel was last copied by hand until someone remembered. This is the ``lens_updates`` loop for
NAVIG itself, and like it **nothing is applied**: one ``update_available`` notice per new
target (a release, or a wheelhouse build), naming ``navig update run`` — which stages,
health-checks and rolls back by itself. A source that cannot answer is logged, not pushed:
a PyPI blip is not news, and the next day's check tries again.

Default ON (``monitors.release_updates.enabled``). Paced from the last recorded check, not
from boot, so a daemon restarted ten times a day still asks once.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger("navig.notify")

NOTIFY_TYPE = "update_available"
INTERVAL_S = 24 * 3600.0
#: First check after boot: let the daemon settle (and never during a restart storm).
BOOT_DELAY_S = 900.0


def state_path() -> Path:
    from navig.platform.paths import config_dir

    return config_dir() / "state" / "release_updates.json"


def read_state(path: Path | None = None) -> dict[str, Any]:
    try:
        return json.loads((path or state_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(state: dict[str, Any], path: Path | None = None) -> None:
    path = path or state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.warning("release update state not saved: %s", exc)


def seconds_until_due(last_check: str | None, *, now: dt.datetime | None = None) -> float:
    if not last_check:
        return 0.0
    try:
        last = dt.datetime.fromisoformat(last_check)
    except ValueError:
        return 0.0
    if last.tzinfo is None:
        last = last.replace(tzinfo=dt.timezone.utc)
    now = now or dt.datetime.now(dt.timezone.utc)
    return max(0.0, INTERVAL_S - (now - last).total_seconds())


def target_key(vi: Any) -> str:
    """What one notice is about: the build id on the wheelhouse channel, else the version."""
    return str(vi.latest_release or vi.latest or "")


def message(vi: Any) -> tuple[str, str]:
    cur = vi.current
    if vi.current_commit:
        cur += f" ({vi.current_commit[:9]})"
    new = vi.latest or "?"
    if vi.latest_commit:
        new += f" ({vi.latest_commit[:9]})"
    return (
        "NAVIG update available",
        f"{cur} → {new} via {vi.source_name}.\n"
        "Apply with `navig update run`: the release is staged beside the live one, health-checked, "
        "and rolled back automatically if the daemon does not come back healthy.",
    )


def plan_local() -> Any:
    """This node's VersionInfo through the same engine `navig update check` uses."""
    from navig.config import ConfigManager
    from navig.update.lifecycle import UpdateEngine
    from navig.update.sources import engine_inputs
    from navig.update.targets import UpdateTarget

    source, _channel, cfg = engine_inputs(ConfigManager(), None)
    engine = UpdateEngine([UpdateTarget(node_id="local", type="local")], source=source,
                          remote_ops=object(), config=cfg)
    return engine.plan().version_infos["local"]


async def check_once(*, state_file: Path | None = None) -> dict[str, Any] | None:
    """One pass. Returns the saved state, or None when the pass itself failed. Never raises."""
    try:
        vi = await asyncio.to_thread(plan_local)
    except Exception as exc:  # noqa: BLE001 — a bad pass must not end the loop
        logger.warning("release update check failed: %s", exc)
        return None
    state = read_state(state_file)
    state["last_check"] = dt.datetime.now(dt.timezone.utc).isoformat()
    state["current"] = vi.current
    state["latest"] = vi.latest
    state["error"] = vi.error
    if vi.error:
        logger.info("release update check: %s", vi.error)
    elif vi.needs_update:
        key = target_key(vi)
        if key and state.get("notified") != key:
            title, body = message(vi)
            try:
                from navig.notify import dispatch

                await dispatch(NOTIFY_TYPE, title, body, priority="normal",
                               data={"current": vi.current, "latest": vi.latest, "target": key})
                state["notified"] = key
            except Exception:  # noqa: BLE001 — the next pass retries (notified stays unset)
                logger.debug("release update notify failed", exc_info=True)
    try:
        await _check_hosts(state)
    except Exception as exc:  # noqa: BLE001 — host visibility must never break the release check
        logger.info("host update check failed: %s", exc)
    write_state(state, state_file)
    return state


def watch_hosts() -> list[str | None]:
    """``update.watch_hosts`` (names), else this machine when it is Linux."""
    from navig.config import ConfigManager

    cfg = ConfigManager().get("update", {}) or {}
    hosts = list((cfg if isinstance(cfg, dict) else {}).get("watch_hosts") or [])
    if hosts:
        return hosts
    return [None] if sys.platform.startswith("linux") else []


async def _check_hosts(state: dict[str, Any], hosts: list[str | None] | None = None) -> None:
    """One notice when a watched host's attention set CHANGES (security fixes, an old pending
    reboot, unpinned images) — not every day it stays the same."""
    from navig.update.system import collect_host_updates

    hosts = watch_hosts() if hosts is None else hosts
    if not hosts:
        return
    rows = [await collect_host_updates(h) for h in hosts]
    seen = dict(state.get("hosts") or {})
    lines = []
    for r in rows:
        if r.upgradable is None and r.containers is None:
            continue  # could not read this host today; say nothing rather than guess
        fp = r.fingerprint() if r.attention else ""
        if fp and seen.get(r.host) != fp:
            lines.append(f"{r.host}: " + ", ".join(r.attention))
        seen[r.host] = fp
    state["hosts"] = seen
    if lines:
        from navig.notify import dispatch

        await dispatch(
            NOTIFY_TYPE,
            "Host updates need attention",
            "\n".join(lines) + "\nDetails: `navig update system`.",
            priority="normal",
            data={"hosts": [r.to_dict() for r in rows]},
        )


async def run_release_update_monitor() -> None:
    await asyncio.sleep(BOOT_DELAY_S)
    while True:
        wait = seconds_until_due(read_state().get("last_check"))
        if wait > 0:
            await asyncio.sleep(min(wait, INTERVAL_S))
            continue
        state = await check_once()
        await asyncio.sleep(60.0 if state is not None else 3600.0)
