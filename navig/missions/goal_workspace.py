"""The folder a full-grant standing goal builds in.

One directory per goal under the data dir. It is the cycle's working directory, it is
listed in the next cycle's prompt (so a build continues instead of starting again), and
it is what ``navig goal files`` / ``navig goal open`` and the deck show the operator.

Layout::

    <data dir>/goals/<goal id>/
        …                    what the goal built
        screenshots/         pages its browser captured
        .browser/            its browser profile (cookies survive cycles) — never listed
        .navig-goal/         cycles.jsonl: which files each cycle changed — never listed
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BROWSER_DIR = ".browser"
META_DIR = ".navig-goal"
SCREENSHOT_DIR = "screenshots"
#: Never listed and never counted as "built": the goal's own bookkeeping and the usual
#: dependency / cache trees a build leaves behind.
_HIDDEN_DIRS = frozenset(
    {BROWSER_DIR, META_DIR, "node_modules", ".git", "__pycache__", ".venv", "venv", ".cache"}
)
#: A walk stops here: a goal that unpacked a dependency tree must not stall its own cycle.
MAX_WALK_FILES = 5000
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PAGE_SUFFIXES = (".html", ".htm")


def goal_dir(goal_id: str, *, create: bool = False) -> Path:
    """The goal's folder. Raises ``ValueError`` for an id that is not a plain token."""
    if not _SAFE_ID.match(str(goal_id or "")):
        raise ValueError(f"not a goal id: {goal_id!r}")
    from navig.platform import paths

    folder = paths.data_dir() / "goals" / str(goal_id)
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def scan(folder: Path) -> dict[str, tuple[int, float]]:
    """``{relative posix path: (size, mtime)}`` for the files a goal built."""
    found: dict[str, tuple[int, float]] = {}
    if not folder.is_dir():
        return found
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in _HIDDEN_DIRS]
        for name in files:
            path = Path(root) / name
            try:
                stat = path.stat()
            except OSError:
                continue
            found[path.relative_to(folder).as_posix()] = (stat.st_size, stat.st_mtime)
            if len(found) >= MAX_WALK_FILES:
                return found
    return found


def list_files(goal_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    """The goal's files, newest first: ``path``, ``size``, ``modified`` (ISO, UTC)."""
    try:
        folder = goal_dir(goal_id)
    except ValueError:
        return []
    rows = [
        {
            "path": rel,
            "size": size,
            "modified": datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for rel, (size, mtime) in scan(folder).items()
    ]
    rows.sort(key=lambda r: (r["modified"], r["path"]), reverse=True)
    return rows[: max(0, limit)]


def changed(before: dict[str, tuple[int, float]], after: dict[str, tuple[int, float]]) -> list[str]:
    """Files that are new or different in *after*, in path order."""
    return sorted(rel for rel, sig in after.items() if before.get(rel) != sig)


def record_cycle(goal_id: str, cycle: int, files: list[str]) -> None:
    """Append what a cycle changed to the goal's own log. Best-effort."""
    try:
        meta = goal_dir(goal_id, create=True) / META_DIR
        meta.mkdir(exist_ok=True)
        line = json.dumps(
            {"cycle": cycle, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "files": files},
            ensure_ascii=False,
        )
        with (meta / "cycles.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except (OSError, ValueError):
        logger.warning("goal %s: the cycle's file list could not be recorded", goal_id, exc_info=True)


def last_cycle_files(goal_id: str) -> list[str]:
    """The files the most recent recorded cycle changed (empty when none)."""
    try:
        log = goal_dir(goal_id) / META_DIR / "cycles.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError):
        return []
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        files = entry.get("files")
        if isinstance(files, list):
            return [str(f) for f in files]
    return []


def resolve_inside(folder: Path, relative: str) -> Path | None:
    """*relative* as a real path inside *folder*, or ``None`` when it escapes it."""
    try:
        root = folder.resolve()
        target = (root / str(relative or "")).resolve()
    except OSError:
        return None
    if target != root and root not in target.parents:
        return None
    parts = target.relative_to(root).parts
    if parts and parts[0] in (BROWSER_DIR, META_DIR):
        return None
    return target


def remove_folder(goal_id: str) -> bool:
    """Delete a goal's folder and everything in it. True when it is gone afterwards.

    Links are removed, never followed (``shutil.rmtree`` does not traverse symlinks or
    junctions), so a build that linked a dependency tree cannot take that tree with it.
    """
    import shutil
    import stat

    try:
        folder = goal_dir(goal_id)
    except ValueError:
        return False
    if not folder.exists():
        return True

    def _writable(func, path, _exc):  # a read-only file (a .git object) is still ours to delete
        os.chmod(path, stat.S_IWRITE)
        func(path)

    try:
        # `onerror` exists on every supported Python (3.10+); its replacement `onexc`
        # only from 3.12. Both hand the handler (function, path, error).
        shutil.rmtree(folder, onerror=_writable)
    except OSError:
        logger.warning("goal %s: its folder could not be fully deleted", goal_id, exc_info=True)
    return not folder.exists()


# ── A link the operator can open from anywhere ───────────────────────────────
#
# A build goal's page is on the brain; the operator reads its report on a phone. The
# link carries its own proof: an expiry and an HMAC over (goal id, expiry), keyed from
# the install's deck key. Nothing is stored, a link opens ONE goal's folder read-only,
# it stops working when it expires or when the deck key is rotated, and
# ``goals.share_links: false`` turns both the links and the route off.

SHARE_TTL_SECONDS = 7 * 24 * 3600
_SHARE_TOKEN = re.compile(r"^([0-9]{9,12})\.([0-9a-f]{40})$")


def _share_secret() -> bytes | None:
    try:
        from navig.config import get_config_manager
        from navig.core.coerce import coerce_bool

        cm = get_config_manager()
        if not coerce_bool(cm.get("goals.share_links"), default=True):
            return None
        key = str(cm.get("deck.api_key") or "").strip()
    except Exception:  # noqa: BLE001 — no readable key, no links
        return None
    if not key:
        return None
    import hashlib

    return hashlib.sha256(b"navig-goal-share-v1:" + key.encode("utf-8")).digest()


def _share_signature(secret: bytes, goal_id: str, expiry: int) -> str:
    import hashlib
    import hmac

    return hmac.new(secret, f"goal-view:{goal_id}:{expiry}".encode(), hashlib.sha256).hexdigest()[:40]


def share_token(goal_id: str, *, ttl_seconds: int = SHARE_TTL_SECONDS, now: float | None = None) -> str:
    """A token that opens *goal_id*'s folder until it expires. ``""`` when links are off."""
    import time

    secret = _share_secret()
    if secret is None or not _SAFE_ID.match(str(goal_id or "")):
        return ""
    expiry = int((time.time() if now is None else now) + max(60, int(ttl_seconds)))
    return f"{expiry}.{_share_signature(secret, goal_id, expiry)}"


def check_share_token(goal_id: str, token: str, *, now: float | None = None) -> bool:
    """Whether *token* opens *goal_id* right now. Constant-time on the signature."""
    import hmac
    import time

    match = _SHARE_TOKEN.match(str(token or ""))
    secret = _share_secret()
    if match is None or secret is None or not _SAFE_ID.match(str(goal_id or "")):
        return False
    expiry = int(match.group(1))
    if expiry < (time.time() if now is None else now):
        return False
    return hmac.compare_digest(match.group(2), _share_signature(secret, goal_id, expiry))


def share_url(goal_id: str, page: str | None = None) -> str:
    """The address of a goal's page for the operator, or ``""`` when there is none to give.

    Needs a page, links switched on, and the install's public edge address
    (``cloud.lighthouse_url``). The edge only forwards a keyless request on its
    tenant path (``/os/<tenant>/api/deck/…``; plain ``/api/*`` wants the deck key as a
    Bearer, which a link cannot carry), and the brain's uplink accepts that path
    without a Bearer for this one signed route.
    """
    from urllib.parse import quote

    target = page or main_page(goal_id)
    token = share_token(goal_id) if target else ""
    if not token:
        return ""
    try:
        from navig.cloud.uplink import api_key_hash
        from navig.config import get_config_manager

        cm = get_config_manager()
        base = str(cm.get("cloud.lighthouse_url") or "").strip().rstrip("/")
        tenant = api_key_hash(str(cm.get("deck.api_key") or "").strip())
    except Exception:  # noqa: BLE001
        base, tenant = "", ""
    if not base.startswith("https://") or not tenant:
        return ""
    return f"{base}/os/{tenant}/api/deck/board/goals/{goal_id}/view/{token}/{quote(target)}"


def main_page(goal_id: str) -> str | None:
    """The page to open for a goal: ``index.html`` nearest the top, else its newest page."""
    pages = [r["path"] for r in list_files(goal_id, limit=MAX_WALK_FILES) if r["path"].lower().endswith(_PAGE_SUFFIXES)]
    if not pages:
        return None
    indexes = [p for p in pages if p.rsplit("/", 1)[-1].lower() in ("index.html", "index.htm")]
    if indexes:
        return min(indexes, key=lambda p: (p.count("/"), p))
    return pages[0]


def newest_screenshot(goal_id: str) -> Path | None:
    """The latest picture in the goal's ``screenshots/`` folder."""
    try:
        shots = goal_dir(goal_id) / SCREENSHOT_DIR
        files = [p for p in shots.iterdir() if p.is_file()]
    except (OSError, ValueError):
        return None
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def prompt_listing(goal_id: str, *, limit: int = 40) -> str:
    """The paragraph a cycle's prompt carries about the goal's folder."""
    folder = goal_dir(goal_id, create=True)
    rows = list_files(goal_id, limit=limit + 1)
    head = (
        f"Your folder is {folder}. It is your working directory: relative paths and "
        "commands land there, and it is kept between cycles."
    )
    if not rows:
        return head + " It is empty — nothing has been built yet."
    lines = [f"- {r['path']} ({r['size']} bytes, {r['modified']})" for r in rows[:limit]]
    more = "\n- … (more files; list the folder to see them)" if len(rows) > limit else ""
    return head + " It already holds (newest first):\n" + "\n".join(lines) + more
