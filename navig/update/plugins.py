"""Which installed NAVIG plugins are behind their channel — ``navig plugin outdated``.

Read-only. A plugin is updated by the next ``navig update run`` (the release set carries
every installed ``navig-*`` dist), so this answers "what would move", per dist:

* ``stable`` channel → the newest version on PyPI (one JSON GET per plugin, in parallel);
* ``wheelhouse`` channel → the version of that dist's wheel in the newest wheelhouse;
* editable / local installs are reported as such — they track their checkout, not a channel.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from navig.update.models import _version_lt
from navig.update.release_set import is_navig_family
from navig.update.slots import normalize_dist

_PYPI_TIMEOUT = 8


@dataclass
class PluginRow:
    name: str
    current: str
    latest: str | None = None
    status: str = "unknown"  # current | outdated | local | unpublished | error
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "current": self.current, "latest": self.latest,
                "status": self.status, "detail": self.detail}


def installed_plugins() -> list[dict[str, Any]]:
    """Every ``navig-*`` dist in this interpreter (not the core)."""
    import importlib.metadata as md

    out: dict[str, dict[str, Any]] = {}
    for d in md.distributions():
        name = d.metadata.get("Name") or ""
        if not name or not is_navig_family(name) or normalize_dist(name) == "navig":
            continue
        raw = d.read_text("direct_url.json")
        try:
            direct = json.loads(raw) if raw else None
        except ValueError:
            direct = None
        out.setdefault(normalize_dist(name), {"name": name, "version": d.version, "direct_url": direct})
    return sorted(out.values(), key=lambda r: normalize_dist(r["name"]))


def _pypi_latest(name: str) -> tuple[str | None, str | None]:
    import urllib.request

    url = f"https://pypi.org/pypi/{normalize_dist(name)}/json"
    try:
        with urllib.request.urlopen(url, timeout=_PYPI_TIMEOUT) as resp:  # noqa: S310 — fixed host
            data = json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", None)
        if code == 404:
            return None, "not on PyPI"
        return None, f"PyPI: {exc}"
    return (data.get("info") or {}).get("version"), None


def _is_local(direct: dict[str, Any] | None) -> bool:
    if not direct:
        return False
    return bool((direct.get("dir_info") or {}).get("editable"))


def outdated(channel: str = "stable", manifest: Any = None,
             dists: list[dict[str, Any]] | None = None, fetch=_pypi_latest) -> list[PluginRow]:
    dists = installed_plugins() if dists is None else dists
    rows = [PluginRow(name=d["name"], current=str(d["version"])) for d in dists]
    by_name = {normalize_dist(d["name"]): d for d in dists}

    def resolve(row: PluginRow) -> None:
        if _is_local(by_name[normalize_dist(row.name)].get("direct_url")):
            row.status, row.detail = "local", "editable checkout — tracks its source"
            return
        if manifest is not None:
            w = manifest.wheel_for(row.name)
            if w is None:
                row.status, row.detail = "unpublished", f"not in wheelhouse {manifest.id}"
                return
            row.latest = w.version
        else:
            latest, err = fetch(row.name)
            if err:
                row.status, row.detail = ("unpublished" if err == "not on PyPI" else "error"), err
                return
            row.latest = latest
        if row.latest and _version_lt(row.current, row.latest):
            row.status = "outdated"
        else:
            row.status = "current"

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(resolve, rows))
    return rows
