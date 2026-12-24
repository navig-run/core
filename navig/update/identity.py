"""What code is THIS process running? One answer for ``version --json``, ``/health`` and the checker.

``navig.__version__`` alone cannot answer it: every wheel built from ``main`` between two tags
says ``3.34.0``. A slot release records its id and commit in ``<prefix>/navig-release.json``;
a hand-installed wheel still carries its commit in the filename pip recorded
(``navig-3.34.0-13a770ac7-py3-none-any.whl`` → ``13a770ac7``). Cheap: one small file read
and one metadata lookup, nothing imported.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

from navig.update.slots import RELEASE_FILE

#: ``navig-3.34.0-13a770ac7-py3-none-any.whl`` (build tag) or ``/tmp/navig-main-<sha>/…``
#: (the hand procedure's staging dir) — both recorded verbatim in ``direct_url.json``.
_COMMIT_IN_WHEEL = re.compile(r"(?:-(?P<sha>[0-9a-f]{7,40})-py3)|(?:navig-main-(?P<dir>[0-9a-f]{7,40}))")


def release_info(prefix: str | None = None) -> dict[str, Any] | None:
    try:
        return json.loads((Path(prefix or sys.prefix) / RELEASE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _wheel_commit() -> str | None:
    try:
        import importlib.metadata as md

        raw = md.distribution("navig").read_text("direct_url.json")
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        url = str(json.loads(raw).get("url") or "")
    except ValueError:
        return None
    m = _COMMIT_IN_WHEEL.search(url)
    if not m:
        return None
    return m.group("sha") or m.group("dir")


def local_identity() -> dict[str, Any]:
    """``{version, release, commit, channel, layout}`` for the running interpreter."""
    try:
        import navig

        version = str(getattr(navig, "__version__", "unknown"))
    except Exception:  # noqa: BLE001
        version = "unknown"
    info = release_info() or {}
    prefix = Path(sys.prefix)
    try:
        in_slot = prefix.parent.name == "releases" or prefix.resolve().parent.name == "releases"
    except OSError:
        in_slot = False
    layout = "slots" if in_slot else "in-place"
    return {
        "version": version,
        "release": info.get("release_id"),
        "commit": info.get("commit") or _wheel_commit(),
        "channel": info.get("channel"),
        "layout": layout,
    }
