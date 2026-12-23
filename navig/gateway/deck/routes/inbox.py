"""Inbox document routing for the Deck API.

Surfaces inbox documents (un-routed files + routed history) with full controls,
backed by the existing ``navig.inbox`` engine (classifier + router + store).

    GET  /api/deck/inbox[?status=&classify=]   → events (pending scan + history)
    POST /api/deck/inbox/{id}/route            → route one into a space/dest
    POST /api/deck/inbox/{id}/skip             → keep in inbox (ignore)
    POST /api/deck/inbox/{id}/reroute          → route to a different space/dest
    POST /api/deck/inbox/process-all           → batch-route; low-confidence → asks

Document routing is FREE (core_ops). The optional ``?classify=llm`` branch is
the only AI-gated bit: without the ``ai_operator`` capability it falls back to
the heuristic BM25 classifier and flags ``needs_ai_operator`` rather than 402.

Registered in ``navig/gateway/deck/__init__.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from navig.inbox.extract_hook import content_for_classify

try:
    from aiohttp import web
except ImportError:
    web = None

logger = logging.getLogger(__name__)

_MIN_CONFIDENCE = 0.30  # below this, ask the user instead of auto-routing


def _ok(data: object, status: int = 200) -> "web.Response":
    return web.json_response({"ok": True, "data": data}, status=status)


def _err(msg: str, status: int = 500) -> "web.Response":
    return web.json_response({"ok": False, "error": msg}, status=status)


def _gateway(request: "web.Request"):
    return request.app.get("gateway") if hasattr(request, "app") else None


def _has_capability(module: str) -> bool:
    try:
        from navig.license import current_status

        return module in list(current_status().capabilities or [])
    except Exception:
        return False


def _find_project_root() -> Path:
    try:
        from navig.commands.plans import _find_project_root as _fpr

        return _fpr()
    except Exception:
        return Path.cwd()


def _space_inbox_dirs() -> list[tuple[Path, str]]:
    """``(.space/inbox dir, space_name)`` for every discovered space.

    Ensures the ``.space/inbox`` folder exists for each real space so the user
    can drop files straight into a space's inbox — "adding a space inbox" is just
    having a space. (Mirrors how ``InboxWatcher`` auto-creates its watched dirs.)
    """
    out: list[tuple[Path, str]] = []
    try:
        from navig.spaces.resolver import discover_space_paths

        for name, cfg in (discover_space_paths() or {}).items():
            base = str(getattr(cfg, "path", "") or "")
            if not base:
                continue
            inbox = Path(base) / ".space" / "inbox"
            try:
                if inbox.parent.exists():  # a real space has a .space/ marker
                    inbox.mkdir(parents=True, exist_ok=True)
            except Exception:
                logger.debug("could not ensure space inbox %s", inbox, exc_info=True)
            out.append((inbox, name))
    except Exception:
        logger.debug("space inbox discovery failed", exc_info=True)
    return out


def _scan_inbox_entries(project_root: Path) -> list[tuple[Path, str | None]]:
    """Un-routed files from global + project + per-space inboxes (deduped).

    Each entry is ``(file, space_name | None)`` so callers can show which space a
    document came from and route it back into that space. ``None`` = the global /
    project inbox (no owning space).
    """
    sources: list[tuple[Path, str | None]] = [
        (project_root / ".navig" / "wiki" / "inbox", None),
        (project_root / ".navig" / "plans" / "inbox", None),
    ]
    # The global inbox lives at `data_dir()/inbox` (navig/inbox/watcher.py). This imported a
    # nonexistent `navig_data_dir`, so the try always failed into `pass` — the deck inbox
    # view NEVER included the global inbox at all.
    try:
        from navig.platform.paths import data_dir

        sources.append((data_dir() / "inbox", None))
    except Exception:
        pass
    sources.extend(_space_inbox_dirs())

    entries: list[tuple[Path, str | None]] = []
    seen: set[str] = set()
    for d, space in sources:
        if not d.is_dir():
            continue
        for f in sorted(d.iterdir()):
            if not f.is_file() or f.name.startswith("."):
                continue
            rp = str(f.resolve())
            if rp not in seen:
                seen.add(rp)
                entries.append((f, space))
    return entries


def _scan_inbox_dirs(project_root: Path) -> list[Path]:
    """Back-compat: just the un-routed files, without space attribution."""
    return [f for f, _ in _scan_inbox_entries(project_root)]


def _inbox_dirs(project_root: Path) -> list[Path]:
    """The dirs the inbox scan reads — the ONLY places a source file may legitimately live.
    Mirrors the sources in _scan_inbox_entries."""
    dirs = [
        project_root / ".navig" / "wiki" / "inbox",
        project_root / ".navig" / "plans" / "inbox",
    ]
    try:
        from navig.platform.paths import data_dir

        dirs.append(data_dir() / "inbox")
    except Exception:
        pass
    dirs.extend(d for d, _ in _space_inbox_dirs())
    return dirs


def _source_in_inbox(source: Path | None, project_root: Path) -> bool:
    """True iff *source* resolves under one of the scanned inbox dirs.

    Security boundary: a ``path:<abs>`` event id is CLIENT-SUPPLIED, so without this a caller
    could route/promote (read, or with ``mode=move`` relocate) an arbitrary file off disk — the
    deck API is reachable remotely via Lighthouse. Legit ``path:`` refs only ever come from the
    inbox scan, so they always live under one of these dirs. ``.resolve()`` collapses ``..`` /
    symlinks before the containment check, so traversal escapes are rejected.
    """
    if source is None:
        return False
    try:
        rp = source.resolve()
    except Exception:  # noqa: BLE001
        return False
    for d in _inbox_dirs(project_root):
        try:
            rp.relative_to(d.resolve())
            return True
        except (ValueError, OSError):
            continue
    return False


def _space_root(space_name: str | None) -> Path | None:
    if not space_name:
        return None
    try:
        from navig.spaces.resolver import discover_space_paths

        cfg = (discover_space_paths() or {}).get(space_name)
        if cfg is not None:
            p = Path(str(getattr(cfg, "path", "")))
            return p if str(p) else None
    except Exception:
        logger.debug("space resolve failed for %s", space_name, exc_info=True)
    return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _resolve_source(event_id: str) -> tuple[Path | None, object | None]:
    """Resolve an event id to a source Path. Pending files use ``path:<abs>``."""
    if event_id.startswith("path:"):
        return Path(event_id[5:]), None
    try:
        eid = int(event_id)
    except ValueError:
        return None, None
    from navig.inbox.store import InboxStore

    ev = InboxStore().get_event(eid)
    return (Path(ev.source_path), ev) if ev else (None, None)


def _route_file(
    source: Path,
    project_root: Path,
    *,
    space: str | None = None,
    destination: str | None = None,
    category: str | None = None,
    mode: str = "copy",
    conflict: str = "rename",
) -> dict:
    """Classify (unless category given), route, and persist. Returns a summary."""
    from navig.inbox.classifier import Classifier, ClassifyResult
    from navig.inbox.extract import _kind_for
    from navig.inbox.router import ConflictStrategy, InboxRouter, RouteMode
    from navig.inbox.store import InboxEvent, InboxStore, RoutingDecision

    is_text = _kind_for(source) == "text"
    extracted = None
    if is_text:
        content = content_for_classify(source, full=True)
    else:
        # Extract a binary ONCE per route: a failed stage is (rightly) not cached, so a
        # second extract() here would re-run the failed OCR/STT/ffmpeg call.
        from navig.inbox.extract import extract, to_markdown
        from navig.inbox.extract_hook import _shared_cache

        extracted = extract(source, cache=_shared_cache())
        content = to_markdown(extracted, source_label=source.name)
    if category:
        cr = ClassifyResult(category=category, confidence=1.0, method="manual")
    else:
        cr = Classifier(use_llm=False).classify(content, filename=source.name)

    root = _space_root(space) or project_root
    dest_override = {cr.category: destination} if destination else None
    router = InboxRouter(
        project_root=root,
        mode=RouteMode(mode) if mode in ("copy", "move", "link") else RouteMode.COPY,
        conflict=(
            ConflictStrategy(conflict)
            if conflict in ("rename", "skip", "overwrite")
            else ConflictStrategy.RENAME
        ),
        dest_override=dest_override,
    )

    if is_text:
        result = router.route(source, cr, dry_run=False)
    else:
        # Binary: preserve the original bytes under _originals/ (never lost) and
        # route the EXTRACTED markdown so the wiki holds searchable text.
        from navig.inbox import retention
        from navig.inbox.extract import to_markdown

        preserved = retention.preserve_original(source, root)
        md = to_markdown(extracted, source_label=source.name, original_preserved=preserved)
        result = router.route_url(str(source), md, f"{source.stem}.md", cr)
    executed = result.status in ("routed", "redirected")

    store = InboxStore()
    ev = InboxEvent(
        source_path=str(source),
        source_type="file",
        filename=source.name,
        size_bytes=source.stat().st_size if source.exists() else 0,
        content_hash=hashlib.sha256(content.encode()).hexdigest()[:16],
        status="routed" if executed else result.status,
    )
    eid = store.insert_event(ev)
    store.insert_decision(
        RoutingDecision(
            event_id=eid,
            category=cr.category,
            confidence=cr.confidence,
            mode=router.mode.value,
            destination=result.destination or "",
            result_path=result.result_path,
            executed=executed,
            classifier=cr.method,
        )
    )
    return {
        "status": result.status,
        "destination": result.destination,
        "result_path": result.result_path,
        "category": cr.category,
        "confidence": cr.confidence,
        "error": result.error,
    }


_URL_FRONTMATTER = re.compile(r"(?m)^url:\s*[\"']?(\S+?)[\"']?\s*$")
_URL_SOURCE_LINE = re.compile(r"(?m)^Source:\s*(https?://\S+)")


def _url_of(content: str) -> str | None:
    """The page a capture came from — `url:` (v1 frontmatter) or `Source:` (legacy)."""
    if not content:
        return None
    head = content[:4000]
    m = _URL_FRONTMATTER.search(head) or _URL_SOURCE_LINE.search(head)
    return m.group(1) if m else None


def _decision_dict(d) -> dict:
    return {
        "category": d.category,
        "confidence": d.confidence,
        "mode": d.mode,
        "destination": d.destination,
        "executed": bool(d.executed),
        "classifier": d.classifier,
    }


async def handle_deck_inbox_list(request: "web.Request") -> "web.Response":
    """List inbox documents: live-scanned pending files + routed history."""
    status = request.rel_url.query.get("status")
    want_llm = request.rel_url.query.get("classify") == "llm"
    project_root = _find_project_root()

    rows: list[dict] = []
    needs_ai = False

    # ── Pending: live-scan the inbox folders and classify on the fly ──────────
    if status in (None, "pending"):
        from navig.inbox.classifier import Classifier
        from navig.inbox.router import InboxRouter

        use_llm = want_llm and _has_capability("ai_operator")
        if want_llm and not use_llm:
            needs_ai = True
        classifier = Classifier(use_llm=use_llm)
        routers: dict[str, InboxRouter] = {}

        def _router_for(space: str | None) -> InboxRouter:
            root = _space_root(space) or project_root
            key = str(root)
            if key not in routers:
                routers[key] = InboxRouter(project_root=root)
            return routers[key]

        def _scan() -> list[dict]:
            out: list[dict] = []
            for f, space in _scan_inbox_entries(project_root):
                # Cheap pass for the live list — filename/kind only, no OCR/STT.
                content = content_for_classify(f, full=False)
                cr = classifier.classify(content, filename=f.name)
                preview = _router_for(space).route(f, cr, dry_run=True)
                from navig.inbox.extract import _kind_for

                out.append({
                    "id": "path:" + str(f.resolve()),
                    "created_at": f.stat().st_mtime,
                    "filename": f.name,
                    "source_path": str(f),
                    # Dup keys for triage: the cheap hash of what the classifier read
                    # (full text for text captures, the filename stub otherwise) and the
                    # captured page — group by url first, hash second.
                    "content_hash": hashlib.sha256(content.encode()).hexdigest()[:16],
                    "url": _url_of(content),
                    "source_type": "file",
                    "status": "pending",
                    "space": space,
                    "kind": _kind_for(f),
                    "decision": {
                        "category": cr.category,
                        "confidence": cr.confidence,
                        "mode": "copy",
                        "destination": preview.destination or "",
                        "executed": False,
                        "classifier": cr.method,
                    },
                })
            return out

        try:
            rows.extend(await asyncio.to_thread(_scan))
        except Exception:
            logger.exception("inbox scan failed")

    # ── History: routed / ignored / error rows from the store ─────────────────
    if status != "pending":
        try:
            from navig.inbox.store import InboxStore

            store = InboxStore()
            for ev in store.list_events(status=status, limit=200):
                decisions = store.decisions_for_event(ev.id) if ev.id else []
                latest = decisions[-1] if decisions else None
                rows.append({
                    "id": str(ev.id),
                    "created_at": ev.created_at,
                    "filename": ev.filename,
                    "source_path": ev.source_path,
                    "source_type": ev.source_type,
                    "status": ev.status,
                    "content_hash": ev.content_hash,
                    "url": None,  # history keeps the hash, not the captured text
                    "decision": _decision_dict(latest) if latest else None,
                })
        except Exception:
            logger.exception("inbox history read failed")

    rows.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
    return _ok({"events": rows, "needs_ai_operator": needs_ai})


async def handle_deck_inbox_route(request: "web.Request") -> "web.Response":
    """Route one document into a chosen space / destination."""
    event_id = request.match_info.get("event_id", "")
    try:
        body = await request.json()
    except Exception:
        body = {}

    source, _ev = _resolve_source(event_id)
    if source is None or not source.exists():
        return _err("source not found", 404)

    project_root = _find_project_root()
    # A path:<abs> event id is client-supplied; only operate on files that live in an inbox dir
    # (route reads and, with mode=move, relocates the source). Closes an arbitrary-file vector.
    if not _source_in_inbox(source, project_root):
        return _err("source is outside the inbox", 403)
    try:
        result = await asyncio.to_thread(
            _route_file,
            source,
            project_root,
            space=body.get("space"),
            destination=body.get("destination"),
            category=body.get("category"),
            mode=body.get("mode", "copy"),
            conflict=body.get("conflict_strategy", "rename"),
        )
    except Exception as exc:
        logger.exception("inbox route failed")
        return _err(str(exc))

    if result.get("status") in ("routed", "redirected"):
        await _emit_inbox_event(request, "inbox_routed", {
            "filename": source.name,
            "category": result.get("category"),
            "destination": result.get("destination"),
        })
        await _reindex(project_root)
    return _ok(result)


async def handle_deck_inbox_skip(request: "web.Request") -> "web.Response":
    """Keep a document in the inbox (mark ignored)."""
    event_id = request.match_info.get("event_id", "")
    from navig.inbox.store import InboxEvent, InboxStore

    store = InboxStore()
    if event_id.startswith("path:"):
        p = Path(event_id[5:])
        # Client-supplied path — never record an inbox event for a file outside the inbox
        # (a stored event is what a later numeric `route` would then act on).
        if not _source_in_inbox(p, _find_project_root()):
            return _err("source is outside the inbox", 403)
        store.insert_event(
            InboxEvent(source_path=str(p), source_type="file", filename=p.name, status="ignored")
        )
        return _ok({"status": "ignored"})
    try:
        eid = int(event_id)
    except ValueError:
        return _err("bad id", 400)
    store.update_event_status(eid, "ignored")
    return _ok({"status": "ignored"})


async def handle_deck_inbox_reroute(request: "web.Request") -> "web.Response":
    """Route a document to a different space / destination (same as route)."""
    return await handle_deck_inbox_route(request)


async def _emit_inbox_event(request: "web.Request", kind: str, payload: dict) -> None:
    """Best-effort SSE broadcast so every surface refreshes live."""
    try:
        gateway = request.app.get("gateway") if hasattr(request, "app") else None
        queue = getattr(gateway, "system_events", None) if gateway else None
        if queue and hasattr(queue, "emit"):
            await queue.emit(kind, payload)
    except Exception as exc:  # never fail a mutation because of telemetry
        logger.debug("inbox SSE emit failed: %s", exc)


async def handle_deck_inbox_promote(request: "web.Request") -> "web.Response":
    """Promote an inbox item up the plan tiers (roadmap / deferred / after-mvp).

    Never deletes: appends a summarized bullet to the active space's plan file and
    drops a wiki record. Body: ``{to_tier, space?, summary?}``.
    """
    event_id = request.match_info.get("event_id", "")
    try:
        body = await request.json()
    except Exception:
        body = {}

    to_tier = body.get("to_tier") or body.get("to") or "roadmap"
    space = body.get("space")
    summary = body.get("summary")
    project_root = _find_project_root()

    # promote reads the source (to derive a summary); a client-supplied path:<abs> must be an
    # inbox file, not an arbitrary one off disk. A None (unknown id) falls through to promote's
    # own graceful handling; only a resolved-but-out-of-inbox source is rejected.
    # A stored URL event (``navig inbox url``) carries the URL as its source_path: there is no
    # file to read, so the containment check does not apply to it.
    src, _ev = _resolve_source(event_id)
    is_url_event = (
        _ev is not None
        and getattr(_ev, "source_type", "") == "url"
        and re.match(r"(?i)^https?://", str(getattr(_ev, "source_path", ""))) is not None
    )
    if src is not None and not is_url_event and not _source_in_inbox(src, project_root):
        return _err("source is outside the inbox", 403)

    from navig.inbox.promotion import promote as _promote
    from navig.inbox.store import InboxStore

    try:
        result = await asyncio.to_thread(
            _promote,
            event_id,
            to_tier=to_tier,
            space=space,
            summary=summary,
            project_root=project_root,
            store=InboxStore(),
        )
    except Exception as exc:
        logger.exception("inbox promote failed")
        return _err(str(exc))

    if not result.get("ok"):
        return _err(result.get("error") or "promotion failed", 400)

    await _emit_inbox_event(request, "inbox_promoted", {
        "to_tier": result["to_tier"],
        "plan_file": result["plan_file"],
        "summary": result["summary"],
    })
    # Refresh searchable index so the promoted bullet/record reaches the LLM context.
    await _reindex(project_root)
    return _ok(result)


async def _reindex(project_root: Path) -> None:
    """Incrementally re-index .navig/wiki + plans so new content is searchable."""
    try:
        from navig.memory.project_indexer import ProjectIndexer

        await asyncio.to_thread(lambda: ProjectIndexer(project_root).update_incremental())
    except Exception as exc:  # noqa: BLE001
        logger.debug("reindex skipped: %s", exc)


def _unique_path(dest_dir: Path, filename: str) -> Path:
    """A non-colliding path in *dest_dir* for *filename* (basename only)."""
    safe = Path(filename).name or "upload.bin"
    target = dest_dir / safe
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    i = 1
    while True:
        cand = dest_dir / f"{stem}_{i}{suffix}"
        if not cand.exists():
            return cand
        i += 1


def _upload_dest(space: str | None) -> Path:
    """Resolve where dropped files land: a space's ``.space/inbox`` or global."""
    if space:
        root = _space_root(space)
        if root is not None:
            return root / ".space" / "inbox"
    # Canonical global inbox = `data_dir()/inbox`. This imported a nonexistent
    # `navig_data_dir`, so it always fell through to the wiki inbox instead.
    try:
        from navig.platform.paths import data_dir

        return data_dir() / "inbox"
    except Exception:
        return _find_project_root() / ".navig" / "wiki" / "inbox"


async def handle_deck_inbox_upload(request: "web.Request") -> "web.Response":
    """Accept dropped files (multipart) into an inbox folder for processing.

    Body (``multipart/form-data``):
      ``files`` — one or more file parts (repeatable)
      ``space`` — optional space name → writes into that space's ``.space/inbox/``

    Files land in the target inbox dir, where the normal scan/classify/route
    pipeline picks them up — they appear as ``pending`` in ``GET /api/deck/inbox``.
    """
    ctype = request.content_type or ""
    if "multipart/form-data" not in ctype:
        return _err("expected multipart/form-data", 400)

    try:
        reader = await request.multipart()
    except Exception:
        return _err("could not read upload", 400)

    space: str | None = None
    files: list[tuple[str, bytes]] = []
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "space":
            val = await part.read()
            space = val.decode("utf-8", "replace").strip() or None
        elif part.name in ("files", "file") and part.filename:
            files.append((part.filename, await part.read()))

    if not files:
        return _err("no files in upload", 400)

    dest = _upload_dest(space)
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return _err(f"could not open inbox folder: {exc}", 500)

    saved = 0
    errors = 0
    for filename, data in files:
        try:
            _unique_path(dest, filename).write_bytes(data)
            saved += 1
        except Exception:
            logger.exception("inbox upload write failed for %s", filename)
            errors += 1

    return _ok({"saved": saved, "errors": errors, "space": space, "dest": str(dest)})


async def handle_deck_inbox_capture(request: "web.Request") -> "web.Response":
    """Capture a page / selection / link / signal into the inbox (PRODUCER path).

    Body (JSON), legacy: ``{type?, url?, title?, content?, selection?, space?}`` — written as
    a plain markdown note, exactly as before. **Navig Capture v1** (``navig.inbox.capture_v1``)
    adds ``{v: 1, kind, project?, hint?, note?, id?, meta: {site, conversation_id,
    message_ids, role, images}, client: {id, version}, captured_at}``; the note then carries
    YAML frontmatter and, when Recall is enabled, is indexed at once (``recall`` in the
    answer) so ``navig recall search`` finds it. A repeat of a v1 ``id`` (an offline queue
    retrying after a lost answer) returns the note already written instead of a copy.
    Content is capped at 2 MB (413). Used by the Dock and by signals.
    """
    from navig.inbox import capture_v1

    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "status", None) == 413:  # over the server's own body cap: never an empty note
            return _err("capture is larger than this NAVIG accepts", 413)
        body = {}
    try:
        cap = capture_v1.parse_body(body)
    except capture_v1.CaptureError as exc:
        return _err(str(exc), exc.status)
    space = body.get("space") if isinstance(body, dict) else None
    note = capture_v1.render_note(cap)
    kind = cap.kind
    title = cap.title

    slug = capture_v1.slug_for(title)
    dest = _upload_dest(space)
    try:
        dest.mkdir(parents=True, exist_ok=True)
        if cap.is_v1:
            target = dest / f"{slug}--{cap.id}.md"
            if target.exists():
                return _ok({"captured": True, "duplicate": True, "path": str(target), "type": kind,
                            "space": space, "id": cap.id, "v": cap.v})
        else:
            target = _unique_path(dest, f"{slug}.md")
        from navig.core.yaml_io import atomic_write_text

        atomic_write_text(target, note)
    except Exception as exc:
        return _err(f"capture write failed: {exc}", 500)

    from navig.inbox.store import InboxEvent, InboxStore

    try:
        InboxStore().insert_event(
            InboxEvent(
                source_path=str(target),
                source_type="url" if cap.url else "capture",
                filename=target.name,
                size_bytes=len(note.encode()),
                status="pending",
            )
        )
    except Exception:  # noqa: BLE001
        logger.debug("capture event insert failed", exc_info=True)

    await _emit_inbox_event(request, "inbox_captured", {"title": title, "type": kind, "dest": str(target)})
    out: dict[str, Any] = {"captured": True, "path": str(target), "type": kind, "space": space}
    if cap.is_v1:
        out.update(id=cap.id, v=cap.v, project=cap.project)
        out["recall"] = await asyncio.to_thread(_recall_index_capture, target)
    return _ok(out)


def _recall_index_capture(path: Path) -> dict[str, Any]:
    """Index one v1 capture into Recall now, so it is searchable at once. Only when the
    operator turned Recall on (``navig recall enable``) — capture alone never opts in."""
    try:
        from navig.config import get_config_manager
        from navig.core.coerce import coerce_bool

        if not coerce_bool(get_config_manager().get("recall.read_local"), default=False):
            return {"indexed": False, "reason": "recall is off (navig recall enable)"}
        from navig.recall.sources.capture import ingest_file

        return ingest_file(path)
    except Exception as exc:  # noqa: BLE001 — the note is written; indexing retries on the next ingest
        logger.warning("recall: indexing the capture failed: %s", type(exc).__name__)
        return {"indexed": False, "error": type(exc).__name__}


async def handle_deck_extract_mode_get(request: "web.Request") -> "web.Response":
    """Current extraction posture (local | auto | cloud) for the inbox."""
    from navig.inbox.extract import ExtractPolicy

    return _ok({"mode": ExtractPolicy.from_config().mode})


async def handle_deck_extract_mode_set(request: "web.Request") -> "web.Response":
    """Set the extraction posture. ``local`` = offline only; ``auto`` = local-first,
    cloud when keys+budget allow; ``cloud`` = prefer cloud providers."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    mode = (body.get("mode") or "").strip().lower()
    if mode not in ("local", "auto", "cloud"):
        return _err("mode must be one of: local | auto | cloud", 400)

    def _persist() -> None:
        from navig.core import Config

        cfg = Config()
        cfg.set("inbox.extract.mode", mode, scope="global")
        cfg.save(scope="global")

    try:
        await asyncio.to_thread(_persist)
    except Exception as exc:
        logger.exception("set extract mode failed")
        return _err(str(exc))
    return _ok({"mode": mode})


async def handle_deck_plan_context(request: "web.Request") -> "web.Response":
    """Canonical context snapshot — the one engine every surface should consume
    instead of re-reading ``.navig/`` (replaces forge/spaces TS reimplementations).

    Query: ``?space=<name>`` (default: active space). Returns the PlanContext
    snapshot + the formatted system-prompt block.
    """
    space = request.rel_url.query.get("space")
    project_root = _find_project_root()

    def _gather() -> dict:
        from navig.plans.context import PlanContext

        pc = PlanContext(cwd=project_root)
        snapshot = pc.gather(space)
        return {"snapshot": snapshot, "prompt": pc.format_for_prompt(snapshot)}

    try:
        result = await asyncio.to_thread(_gather)
    except Exception as exc:
        logger.exception("plan context gather failed")
        return _err(str(exc))
    return _ok(result)


async def handle_deck_inbox_process_all(request: "web.Request") -> "web.Response":
    """Batch-route all pending docs. Low-confidence items become route-asks."""
    project_root = _find_project_root()
    gw = _gateway(request)
    reg = getattr(gw, "request_registry", None) if gw else None

    from navig.inbox.classifier import Classifier

    classifier = Classifier(use_llm=False)
    entries = await asyncio.to_thread(_scan_inbox_entries, project_root)

    routed = 0
    asked = 0
    errors = 0
    for f, space in entries:
        content = content_for_classify(f, full=True)
        cr = classifier.classify(content, filename=f.name)

        if cr.confidence < _MIN_CONFIDENCE and reg is not None:
            # Ambiguous — ask the user where it should go.
            src = f  # bind for the closure

            async def _on_answer(answer: dict, _src: Path = src, _space: str | None = space) -> None:
                choice = answer.get("choice")
                if choice in (None, "skip"):
                    from navig.inbox.store import InboxEvent, InboxStore

                    InboxStore().insert_event(
                        InboxEvent(
                            source_path=str(_src), source_type="file",
                            filename=_src.name, status="ignored",
                        )
                    )
                    return
                await asyncio.to_thread(
                    _route_file, _src, project_root,
                    category=choice if isinstance(choice, str) else None,
                    destination=answer.get("custom"),
                    space=_space,
                )

            await reg.create(
                kind="route",
                title=f"Where should '{f.name}' go?",
                body=f"navig isn't sure ({cr.confidence:.0%} confidence). Pick a destination.",
                options=[
                    {"id": cr.category, "label": f"Route to {cr.category}"},
                    *[{"id": alt, "label": f"Route to {alt}"} for alt, _ in cr.alternatives[:2]],
                    {"id": "skip", "label": "Keep in inbox"},
                ],
                allow_custom=True,
                source="inbox",
                priority="normal",
                on_answer=_on_answer,
            )
            asked += 1
            continue

        try:
            res = await asyncio.to_thread(
                _route_file, f, project_root, category=cr.category, space=space
            )
            if res.get("status") in ("routed", "redirected"):
                routed += 1
            else:
                errors += 1
        except Exception:
            logger.exception("process-all route failed for %s", f)
            errors += 1

    return _ok({"routed": routed, "asks": asked, "errors": errors, "total": len(entries)})
