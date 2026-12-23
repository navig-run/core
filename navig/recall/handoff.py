"""Give the Recall bank what another tool just changed: snapshot → changed → ingest + extract.

The session finisher snapshots transcripts **before** nudging sessions, then hands the
snapshot here after the run, so exactly the sessions that wrote during the run are read.
Used in-process by `navig sessions finish`; `tools/sessions/finish_sessions.py` keeps its
own subprocess version of the same three helpers so it stays runnable without navig.

Consent lives here, because the CLI's gates sit in its command layer and not in
:func:`navig.recall.extract.run_extraction`:

* no ``recall.read_local`` → nothing is read, nothing is ingested;
* no ``recall.extract.remote`` → the bank is **ingested** (local) but never sent to a
  model, and the report says so.

Everything is best-effort: an exception becomes a ``{"skipped": ...}`` row, never a raised
error — the tool that called us has its own job to finish.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Delivered at the end of a finish run: changed transcripts → ingest → budgeted extraction.
__all__ = ["transcript_files", "snapshot", "changed_paths", "source_ids_for", "extract_changed"]

#: A test may open the real path only by turning this on deliberately (monkeypatch);
#: otherwise nothing under pytest reads the operator's transcripts or spends money.
_TEST_HOOK_ALLOW = False


def transcript_files() -> list[Path]:
    """Claude Code top-level session transcripts — the same discovery Recall's source uses."""
    from navig.recall.sources.claude_code import claude_homes  # noqa: PLC0415

    out: list[Path] = []
    seen: set[str] = set()
    for home in claude_homes():
        try:
            files = sorted((home / "projects").glob("*/*.jsonl"))
        except OSError:
            continue
        for f in files:
            key = str(f)
            if key not in seen:
                seen.add(key)
                out.append(f)
    return out


def snapshot(paths: list[Path]) -> dict[str, int]:
    """``path → mtime_ns`` for every transcript readable right now.

    An empty (or fully unreadable) snapshot is the safe direction: :func:`changed_paths`
    yields nothing from it, so a broken environment extracts nothing instead of everything.
    """
    out: dict[str, int] = {}
    for p in paths:
        try:
            out[str(p)] = p.stat().st_mtime_ns
        except OSError:
            continue
    return out


def changed_paths(paths: list[Path], before: dict[str, int]) -> list[Path]:
    """Transcripts that are new or written to since the snapshot."""
    if not before:
        return []
    out: list[Path] = []
    for p in paths:
        try:
            mtime = p.stat().st_mtime_ns
        except OSError:
            continue
        if str(p) not in before or before[str(p)] != mtime:
            out.append(p)
    return out


def source_ids_for(paths: list[Path]) -> list[str]:
    """Recall's source id for a transcript: ``cc:`` + the session-id stem."""
    return [f"cc:{p.stem}" for p in paths]


def _gate(key: str, default: bool = False) -> bool:
    from navig.config import get_config_manager  # noqa: PLC0415
    from navig.core.coerce import coerce_bool  # noqa: PLC0415

    return coerce_bool(get_config_manager().get(key), default=default)


def extract_changed(before: dict[str, int], *, budget: float = 1.0, settle: float = 0.0,
                    include_live: bool = True) -> dict[str, Any]:
    """Ingest and extract the transcripts that changed since *before* — in-process, gated.

    ``settle`` lets a just-nudged session write its report first. ``include_live`` keeps
    sessions written in the last 15 minutes eligible: they are exactly what a finish run
    just changed, their reads are partial-line-safe, and the window cache makes the later
    completion pass cheap for the part already extracted.
    """
    if settle > 0:
        time.sleep(settle)
    if os.environ.get("PYTEST_CURRENT_TEST") and not _TEST_HOOK_ALLOW:
        # Precedent: onboarding/steps.py and daemon/service_manager.py guard the same way —
        # a plugin suite without an isolated config would otherwise read the real bank
        # (recall.read_local is on) and spend the real budget from a test run.
        return {"changed_sources": 0, "skipped": "running under pytest — a test never reads "
                                                 "the real bank or spends"}
    if not _gate("recall.read_local"):
        return {"changed_sources": 0, "skipped": "recall.read_local is off (navig recall enable)"}
    changed = changed_paths(transcript_files(), before)
    if not changed:
        return {"changed_sources": 0, "skipped": "no transcript changed during the run"}
    remote = _gate("recall.extract.remote")
    try:
        from navig.recall.ingest import Ingestor  # noqa: PLC0415

        ingest = Ingestor().run(("claude_code",), paths=changed)
        out: dict[str, Any] = {
            "changed_sources": len(changed),
            "source_ids": source_ids_for(changed),
            "ingested": {"sources_read": ingest.sources_read, "turns_added": ingest.turns_added},
            "ingest_errors": [e for e in ingest.errors][:5],
        }
    except Exception as exc:  # noqa: BLE001 — best-effort by contract
        logger.warning("recall handoff ingest failed: %s", type(exc).__name__)
        return {"changed_sources": len(changed), "skipped": f"ingest failed: {type(exc).__name__}: {exc}"[:300]}
    if not remote:
        out["skipped"] = "ingested locally; recall.extract.remote is off (navig recall enable --remote)"
        return out
    try:
        from navig.config import get_config_manager  # noqa: PLC0415
        from navig.recall.extract import ExtractOptions, run_extraction  # noqa: PLC0415

        def setting(key: str, default: Any) -> Any:
            # Missing or empty falls back; a configured zero is a cap, not an absence.
            value = get_config_manager().get(f"recall.extract.{key}")
            return default if value in (None, "") else value

        opts = ExtractOptions(provider=str(setting("provider", "mimo")),
                              model=str(setting("model", "mimo-v2.6-flash")),
                              budget_usd=max(0.0, float(budget)),
                              day_cap_usd=float(setting("budget_usd_day", 20.0)),
                              focus=("all",), include_live=include_live,
                              source_ids=tuple(out["source_ids"]))
        rep = run_extraction(Ingestor(), opts)
        out.update({"extracted": {"calls": rep.calls, "items": rep.items,
                                  "records_created": rep.records_created,
                                  "records_updated": rep.records_updated,
                                  "cost_usd": round(rep.cost_usd, 4),
                                  "cached": rep.cached, "parse_errors": rep.parse_errors},
                    "stopped": rep.stopped or None, "ok": not rep.stopped})
    except Exception as exc:  # noqa: BLE001 — the bank must never fail the caller
        logger.warning("recall handoff extract failed: %s", type(exc).__name__)
        out["skipped"] = f"extract failed: {type(exc).__name__}: {exc}"[:300]
    return out
