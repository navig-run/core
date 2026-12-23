"""
navig.agent.speculative — Speculative Execution Engine (FC1).

Pre-execute predicted tool calls speculatively while the LLM is
generating its next response.  When the model actually requests a
tool that was already cached, the result is served instantly
(~27 % latency reduction on repetitive workflows).

Safety invariants:
  - ONLY read-only tools are ever speculated.
  - 5 s timeout per speculative call.
  - Auto-disable when hit rate drops below 20 %.
  - All pending tasks cancelled on session end.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from typing import Any

from navig.core.coerce import coerce_bool

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.debug("Invalid integer env %s=%r; using default %s", name, raw, default)
        return default
    if value < min_value or value > max_value:
        logger.debug(
            "Out-of-range integer env %s=%r (expected %s..%s); using default %s",
            name,
            raw,
            min_value,
            max_value,
            default,
        )
        return default
    return value


def _env_float(name: str, default: float, *, min_value: float, max_value: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.debug("Invalid float env %s=%r; using default %.3f", name, raw, default)
        return default
    if value < min_value or value > max_value:
        logger.debug(
            "Out-of-range float env %s=%r (expected %.3f..%.3f); using default %.3f",
            name,
            raw,
            min_value,
            max_value,
            default,
        )
        return default
    return value

# ─────────────────────────────────────────────────────────────
# Tool classification — speculation whitelist
# ─────────────────────────────────────────────────────────────

#: Tools safe to speculate + serve from the 60s cache. The bar is stricter than
#: "read-only": the result must stay valid within the TTL. A local *mutating* tool
#: clears the cache (see SpeculativeExecutor.execute), so file/git/code reads are
#: fine — an edit invalidates them. But reads whose result changes EXTERNALLY, with
#: no local tool to trigger that clear (a background task's status/output, live host
#: metrics, streaming logs, `docker ps` container state), must NOT be here: a stale
#: 60s hit returns wrong state (e.g. "running" for a task that already finished).
#: Those are excluded on purpose.
READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "grep_search",
        "file_search",
        "semantic_search",
        "list_dir",
        "list_files",
        "get_errors",
        "list_code_usages",
        "search",
        "web_fetch",
        "domain_lookup",
        "wiki_search",
        "wiki_read",
        "kb_lookup",
        "memory_read",
        "fts_search",
        "navig_file_show",
        "navig_file_list",
        "navig_file_get",
        "navig_db_list",
        "navig_host_show",
        "navig_app_list",
        "navig_app_show",
        "navig_web_vhosts",
        "git_status",
        "git_diff",
        "git_log",
        "git_stash_list",
        "remote_file_read",
        "lsp_diagnostics",
        "lsp_definition",
        "lsp_references",
        "lsp_symbols",
        "get_plan_context",
        "todo_show",
        "worktree_list",
    }
)

#: Read-only tools kept OUT of :data:`READ_ONLY_TOOLS` because their result changes
#: externally (see above). Never speculate or cache these — but they still only
#: inspect state, so a classifier asking "read or action?" must count them as reads.
VOLATILE_READ_TOOLS: frozenset[str] = frozenset(
    {
        "background_task_status",
        "background_task_output",
        "navig_docker_logs",
        "navig_host_monitor",
    }
)


# ─────────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────────


@dataclass
class ToolCallRecord:
    """A single recorded tool invocation for pattern analysis."""

    tool: str
    args: dict[str, Any]
    timestamp: float


@dataclass
class Prediction:
    """A predicted next tool call with estimated confidence."""

    tool: str
    args: dict[str, Any]
    confidence: float


# ─────────────────────────────────────────────────────────────
# Prediction engine — bigram frequency analysis
# ─────────────────────────────────────────────────────────────


class PredictionEngine:
    """Predict the next tool call based on bigram frequency analysis.

    Tracks sequential tool-call history and learns which tool
    typically follows which.  Argument prediction uses the most
    recent invocation of the predicted tool.
    """

    MAX_HISTORY: int = 20
    MIN_CONFIDENCE: float = 0.3
    MAX_PREDICTIONS: int = 2

    def __init__(self) -> None:
        self.MAX_HISTORY = _env_int(
            "NAVIG_SPEC_MAX_HISTORY",
            self.MAX_HISTORY,
            min_value=5,
            max_value=500,
        )
        self.MIN_CONFIDENCE = _env_float(
            "NAVIG_SPEC_MIN_CONFIDENCE",
            self.MIN_CONFIDENCE,
            min_value=0.0,
            max_value=1.0,
        )
        self.MAX_PREDICTIONS = _env_int(
            "NAVIG_SPEC_MAX_PREDICTIONS",
            self.MAX_PREDICTIONS,
            min_value=1,
            max_value=10,
        )
        self._history: deque[ToolCallRecord] = deque(maxlen=self.MAX_HISTORY)
        self._bigrams: Counter[tuple[str, str]] = Counter()
        self._arg_patterns: dict[str, list[dict[str, Any]]] = defaultdict(list)

    # ── Recording ──────────────────────────────────────────

    def record(self, tool: str, args: dict[str, Any]) -> None:
        """Record a tool call for future pattern learning."""
        record = ToolCallRecord(tool=tool, args=args, timestamp=time.time())

        # Update bigram: (previous_tool → current_tool).
        if self._history:
            prev = self._history[-1].tool
            self._bigrams[(prev, tool)] += 1

        # Track per-tool argument history (keep last 10).
        self._arg_patterns[tool].append(args)
        if len(self._arg_patterns[tool]) > 10:
            self._arg_patterns[tool] = self._arg_patterns[tool][-10:]

        self._history.append(record)

    # ── Prediction ─────────────────────────────────────────

    def predict(self, current_tool: str) -> list[Prediction]:
        """Return up to *MAX_PREDICTIONS* likely next read-only tools."""
        if len(self._history) < 3:
            return []  # not enough data

        # Sum all successors of *current_tool* for normalisation.
        total = sum(count for (prev, _), count in self._bigrams.items() if prev == current_tool)
        if total == 0:
            return []

        predictions: list[Prediction] = []
        for (prev, next_tool), count in self._bigrams.most_common():
            if prev != current_tool:
                continue
            if next_tool not in READ_ONLY_TOOLS:
                continue

            confidence = count / total
            if confidence < self.MIN_CONFIDENCE:
                continue

            predicted_args = self._predict_args(next_tool)
            if predicted_args is not None:
                predictions.append(
                    Prediction(
                        tool=next_tool,
                        args=predicted_args,
                        confidence=confidence,
                    )
                )

            if len(predictions) >= self.MAX_PREDICTIONS:
                break

        return predictions

    # ── Argument heuristics ────────────────────────────────

    def _predict_args(self, tool: str) -> dict[str, Any] | None:
        """Return most-likely arguments for *tool* based on history."""
        recent = self._arg_patterns.get(tool)
        if not recent:
            return None
        # Baseline: repeat the most recent invocation.
        return dict(recent[-1])

    # ── Introspection ──────────────────────────────────────

    @property
    def history_len(self) -> int:
        return len(self._history)

    def clear(self) -> None:
        """Reset all learned data."""
        self._history.clear()
        self._bigrams.clear()
        self._arg_patterns.clear()


# ─────────────────────────────────────────────────────────────
# Speculative cache
# ─────────────────────────────────────────────────────────────


@dataclass
class CachedResult:
    """A speculatively-computed tool result with expiry."""

    tool: str
    args_hash: str
    result: str
    created_at: float
    ttl: float = 60.0

    @property
    def expired(self) -> bool:
        return (time.time() - self.created_at) > self.ttl


class SpeculativeCache:
    """LRU-like cache for speculatively executed tool results."""

    DEFAULT_TTL: float = 60.0

    def __init__(self, max_entries: int = 50) -> None:
        self._cache: dict[str, CachedResult] = {}
        self._max_entries = _env_int(
            "NAVIG_SPEC_CACHE_MAX_ENTRIES",
            max_entries,
            min_value=5,
            max_value=1000,
        )
        self.DEFAULT_TTL = _env_float(
            "NAVIG_SPEC_CACHE_TTL_SEC",
            self.DEFAULT_TTL,
            min_value=1.0,
            max_value=3600.0,
        )
        self._hits: int = 0
        self._misses: int = 0

    # ── Key derivation ─────────────────────────────────────

    @staticmethod
    def _key(tool: str, args: dict[str, Any]) -> str:
        args_str = json.dumps(args, sort_keys=True, default=str)
        return f"{tool}:{hashlib.md5(args_str.encode()).hexdigest()}"

    # ── Get / Put ──────────────────────────────────────────

    def get(self, tool: str, args: dict[str, Any]) -> str | None:
        """Return cached result or *None* (counts hit/miss)."""
        key = self._key(tool, args)
        entry = self._cache.get(key)
        if entry is None:
            self._misses += 1
            return None
        if entry.expired:
            del self._cache[key]
            self._misses += 1
            return None
        self._hits += 1
        return entry.result

    def put(
        self,
        tool: str,
        args: dict[str, Any],
        result: str,
        ttl: float | None = None,
    ) -> None:
        """Store *result* in the cache."""
        key = self._key(tool, args)
        self._cache[key] = CachedResult(
            tool=tool,
            args_hash=key,
            result=result,
            created_at=time.time(),
            ttl=ttl if ttl is not None else self.DEFAULT_TTL,  # 0 is a valid TTL, not "use default"
        )
        self._evict_if_needed()

    # ── Eviction ───────────────────────────────────────────

    def _evict_if_needed(self) -> None:
        """Remove expired entries; then oldest if over *_max_entries*."""
        expired = [k for k, v in self._cache.items() if v.expired]
        for k in expired:
            del self._cache[k]
        while len(self._cache) > self._max_entries:
            oldest_key = min(self._cache, key=lambda k: self._cache[k].created_at)
            del self._cache[oldest_key]

    def contains(self, tool: str, args: dict[str, Any]) -> bool:
        """Check if an unexpired entry exists (does NOT affect hit/miss counters)."""
        key = self._key(tool, args)
        entry = self._cache.get(key)
        if entry is None:
            return False
        if entry.expired:
            del self._cache[key]
            return False
        return True

    def invalidate(self, tool: str, args: dict[str, Any]) -> bool:
        """Remove a specific entry.  Returns True if it existed."""
        key = self._key(tool, args)
        return self._cache.pop(key, None) is not None

    def clear(self) -> None:
        """Drop all entries (does NOT reset counters)."""
        self._cache.clear()

    # ── Stats ──────────────────────────────────────────────

    @property
    def hit_rate(self) -> float:
        total = self._hits + self._misses
        return self._hits / total if total > 0 else 0.0

    @property
    def size(self) -> int:
        return len(self._cache)

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": round(self.hit_rate, 3),
            "entries": self.size,
        }


# ─────────────────────────────────────────────────────────────
# Speculative executor — orchestrates prediction + cache + dispatch
# ─────────────────────────────────────────────────────────────


class SpeculativeExecutor:
    """Wrap the tool dispatch path to serve speculative cache hits
    and launch background pre-execution of predicted calls.

    Parameters
    ----------
    dispatch_fn:
        Callable ``(tool_name, args) -> str`` used to actually execute
        a tool.  Typically ``_AGENT_REGISTRY.dispatch``.
    config:
        Optional dict with keys ``enabled``, ``cache_ttl``,
        ``cache_max_entries``, ``min_hit_rate``.
    """

    #: Disable speculation once hit rate drops below this.
    DEFAULT_MIN_HIT_RATE: float = 0.2
    #: Abort any single speculative call after this.
    SPECULATION_TIMEOUT: float = 5.0

    def __init__(
        self,
        dispatch_fn: Any,
        *,
        config: dict[str, Any] | None = None,
    ) -> None:
        cfg = config or {}
        self._dispatch_fn = dispatch_fn
        self._enabled: bool = coerce_bool(cfg.get("enabled", True), default=True)
        self._min_hit_rate: float = _env_float(
            "NAVIG_SPEC_MIN_HIT_RATE",
            cfg.get("min_hit_rate", self.DEFAULT_MIN_HIT_RATE),
            min_value=0.0,
            max_value=1.0,
        )
        self.SPECULATION_TIMEOUT = _env_float(
            "NAVIG_SPEC_TIMEOUT_SEC",
            self.SPECULATION_TIMEOUT,
            min_value=0.1,
            max_value=60.0,
        )

        self.prediction = PredictionEngine()
        self.cache = SpeculativeCache(
            max_entries=cfg.get("cache_max_entries", 50),
        )
        self.cache.DEFAULT_TTL = _env_float(
            "NAVIG_SPEC_CACHE_TTL_SEC",
            float(cfg.get("cache_ttl", self.cache.DEFAULT_TTL)),
            min_value=1.0,
            max_value=3600.0,
        )

        self._speculation_tasks: list[asyncio.Task[None]] = []

    # ── Public interface ───────────────────────────────────

    def execute(self, tool: str, args: dict[str, Any]) -> str:
        """Execute *tool* synchronously, checking speculative cache first.

        Returns the tool result string (same contract as
        ``AgentToolRegistry.dispatch``).
        """
        is_read_only = tool in READ_ONLY_TOOLS

        # Always record for future prediction.
        self.prediction.record(tool, args)

        # Check cache — speculative hit path (read-only tools only).
        #
        # The operator's block is consulted BEFORE the cache. Every other route here goes
        # through `_dispatch_fn` (= AgentToolRegistry.dispatch), which enforces the policy —
        # but a cache hit returns without ever calling it. `web_fetch` is both read-only and
        # one of the two names shared with the ToolRouter registry, so blocking it would
        # otherwise still hand the model a page body out of this cache.
        if is_read_only:
            from navig.agent.tool_permissions import ToolPermissionDenied, operator_blocks

            if operator_blocks(tool):
                raise ToolPermissionDenied(
                    tool, reason="blocked by the operator's tools.blocked_tools policy"
                )
            cached = self.cache.get(tool, args)
            if cached is not None:
                logger.debug("Speculative HIT: %s", tool)
                return cached

        # Cache miss — execute normally.
        result_str: str = self._dispatch_fn(tool, args)

        # Strict correctness: any mutating tool clears speculative reads.
        if not is_read_only:
            self._cancel_inflight_speculations_no_wait()
            self.cache.clear()
            logger.debug("Speculative cache cleared after mutating tool: %s", tool)

        # Trigger speculation in background (fire-and-forget).
        if self._should_speculate():
            self._launch_speculation(tool)

        return result_str

    async def aexecute(self, tool: str, args: dict[str, Any]) -> str:
        """Async variant of :meth:`execute` — same result contract.

        Offloads the (synchronous, potentially slow) tool dispatch to a worker
        thread via ``asyncio.to_thread`` so the caller's event loop stays free
        during tool I/O. The cache check and the background-speculation launch
        still run ON the loop: ``_launch_speculation`` needs a running loop to
        ``create_task`` (a worker thread has none and would silently skip it), so
        wrapping the whole method in ``to_thread`` would disable speculation.
        """
        is_read_only = tool in READ_ONLY_TOOLS

        # Always record for future prediction.
        self.prediction.record(tool, args)

        # Check cache — speculative hit path (read-only tools only).
        #
        # The operator's block is consulted BEFORE the cache. Every other route here goes
        # through `_dispatch_fn` (= AgentToolRegistry.dispatch), which enforces the policy —
        # but a cache hit returns without ever calling it. `web_fetch` is both read-only and
        # one of the two names shared with the ToolRouter registry, so blocking it would
        # otherwise still hand the model a page body out of this cache.
        if is_read_only:
            from navig.agent.tool_permissions import ToolPermissionDenied, operator_blocks

            if operator_blocks(tool):
                raise ToolPermissionDenied(
                    tool, reason="blocked by the operator's tools.blocked_tools policy"
                )
            cached = self.cache.get(tool, args)
            if cached is not None:
                logger.debug("Speculative HIT: %s", tool)
                return cached

        # Cache miss — run the blocking dispatch OFF the loop so it can't freeze
        # the event loop (and, with it, every concurrent session).
        result_str: str = await asyncio.to_thread(self._dispatch_fn, tool, args)

        # Strict correctness: any mutating tool clears speculative reads.
        if not is_read_only:
            self._cancel_inflight_speculations_no_wait()
            self.cache.clear()
            logger.debug("Speculative cache cleared after mutating tool: %s", tool)

        # Trigger speculation in background (fire-and-forget) — on the loop.
        if self._should_speculate():
            self._launch_speculation(tool)

        return result_str

    # ── Speculation lifecycle ──────────────────────────────

    def _should_speculate(self) -> bool:
        """True if speculation is enabled and hit rate is acceptable."""
        if not self._enabled:
            return False
        # Always speculate until we have at least 5 data points.
        if (self.cache._hits + self.cache._misses) < 5:
            return True
        return self.cache.hit_rate >= self._min_hit_rate

    def _launch_speculation(self, current_tool: str) -> None:
        """Fire-and-forget speculative execution of predicted next calls."""
        predictions = self.prediction.predict(current_tool)
        if not predictions:
            return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No event loop — cannot schedule async tasks.
            return

        for pred in predictions:
            # Skip if already cached (uses contains() to avoid counter side-effects).
            if self.cache.contains(pred.tool, pred.args):
                continue

            task = loop.create_task(
                self._speculative_run(pred),
                name=f"spec:{pred.tool}",
            )
            self._speculation_tasks.append(task)

        # Housekeep completed tasks.
        self._speculation_tasks = [t for t in self._speculation_tasks if not t.done()]

    def _cancel_inflight_speculations_no_wait(self) -> None:
        """Cancel in-flight speculative tasks without awaiting completion."""
        for task in self._speculation_tasks:
            if not task.done():
                task.cancel()
        self._speculation_tasks = [t for t in self._speculation_tasks if not t.done()]

    async def _speculative_run(self, pred: Prediction) -> None:
        """Execute one predicted tool call with timeout."""
        # Lazy, like every other agent_tool_registry import here — the registry
        # imports this module back.
        from navig.agent.agent_tool_registry import is_failure_result

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._dispatch_fn, pred.tool, pred.args),
                timeout=self.SPECULATION_TIMEOUT,
            )
            # A tool that RAN and FAILED does not raise — dispatch returns
            # "[ERROR] …" — so the `except` below never saw it and the failure
            # was cached like any answer. It would then be served as a
            # speculative HIT for the cache's whole TTL: one transient blip
            # pinned as a permanent result the agent never retried. Speculation
            # is an optimisation; caching only successes costs a re-run at worst.
            if is_failure_result(result):
                logger.debug("Speculative discarded (tool reported failure): %s", pred.tool)
                return
            self.cache.put(pred.tool, pred.args, result)
            logger.debug(
                "Speculative pre-exec: %s (conf=%.0f%%)",
                pred.tool,
                pred.confidence * 100,
            )
        except asyncio.TimeoutError:
            logger.debug("Speculative timeout: %s", pred.tool)
        except Exception:
            logger.debug("Speculative failed: %s", pred.tool, exc_info=True)

    async def cancel_speculations(self) -> None:
        """Cancel all in-flight speculative tasks."""
        for task in self._speculation_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._speculation_tasks, return_exceptions=True)
        self._speculation_tasks.clear()

    # ── Stats ──────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "speculating": self._should_speculate(),
            "cache": self.cache.stats,
            "predictions_tracked": self.prediction.history_len,
            "active_speculations": sum(1 for t in self._speculation_tasks if not t.done()),
        }


# ─────────────────────────────────────────────────────────────
# Module-level factory
# ─────────────────────────────────────────────────────────────

_speculative_executor: SpeculativeExecutor | None = None
_speculative_executor_lock = threading.Lock()


def get_speculative_executor(
    dispatch_fn: Any | None = None,
) -> SpeculativeExecutor | None:
    """Return (and lazily create) the singleton ``SpeculativeExecutor``.

    Returns *None* when speculative execution is disabled in config.
    """
    global _speculative_executor
    if _speculative_executor is not None:
        return _speculative_executor

    with _speculative_executor_lock:
        if _speculative_executor is not None:
            return _speculative_executor

        try:
            from navig.config import get_config_manager

            mgr = get_config_manager()
            agent_cfg = mgr.global_config.get("agent", {})
        except Exception:
            agent_cfg = {}

        spec_cfg = agent_cfg.get("speculative", {})
        # coerce_bool: `navig config set agent.speculative.enabled false` stores the
        # string "false" (truthy), which would leave speculative decoding ON.
        if not coerce_bool(spec_cfg.get("enabled", True), default=True):
            return None

        if dispatch_fn is None:
            # Import lazily to avoid circular deps.
            from navig.agent.agent_tool_registry import _AGENT_REGISTRY

            dispatch_fn = _AGENT_REGISTRY.dispatch

        _speculative_executor = SpeculativeExecutor(dispatch_fn, config=spec_cfg)
    return _speculative_executor


def reset_speculative_executor() -> None:
    """Reset the singleton (for testing)."""
    global _speculative_executor
    with _speculative_executor_lock:
        _speculative_executor = None


def get_speculative_runtime_snapshot() -> dict[str, Any]:
    """Return current speculative config + live runtime telemetry.

    This is a side-effect-free status helper for CLI/MCP surfaces.
    It does not create a speculative executor when none exists.
    """
    try:
        from navig.config import get_config_manager

        mgr = get_config_manager()
        agent_cfg = mgr.global_config.get("agent", {})
    except Exception:
        agent_cfg = {}

    spec_cfg = agent_cfg.get("speculative", {})
    # coerce_bool, not bool(): bool("false") is True — a disabled speculative
    # config would otherwise report as enabled in this status helper.
    enabled = coerce_bool(spec_cfg.get("enabled", True), default=True)

    try:
        min_hit_rate = float(spec_cfg.get("min_hit_rate", SpeculativeExecutor.DEFAULT_MIN_HIT_RATE))
    except (ValueError, TypeError):
        min_hit_rate = SpeculativeExecutor.DEFAULT_MIN_HIT_RATE

    try:
        cache_max_entries = int(spec_cfg.get("cache_max_entries", 50))
    except (ValueError, TypeError):
        cache_max_entries = 50

    try:
        cache_ttl = float(spec_cfg.get("cache_ttl", SpeculativeCache.DEFAULT_TTL))
    except (ValueError, TypeError):
        cache_ttl = SpeculativeCache.DEFAULT_TTL

    effective = {
        "max_history": _env_int("NAVIG_SPEC_MAX_HISTORY", PredictionEngine.MAX_HISTORY, min_value=5, max_value=500),
        "min_confidence": _env_float(
            "NAVIG_SPEC_MIN_CONFIDENCE", PredictionEngine.MIN_CONFIDENCE, min_value=0.0, max_value=1.0
        ),
        "max_predictions": _env_int(
            "NAVIG_SPEC_MAX_PREDICTIONS", PredictionEngine.MAX_PREDICTIONS, min_value=1, max_value=10
        ),
        "min_hit_rate": _env_float(
            "NAVIG_SPEC_MIN_HIT_RATE",
            min_hit_rate,
            min_value=0.0,
            max_value=1.0,
        ),
        "timeout_sec": _env_float(
            "NAVIG_SPEC_TIMEOUT_SEC", SpeculativeExecutor.SPECULATION_TIMEOUT, min_value=0.1, max_value=60.0
        ),
        "cache_max_entries": _env_int(
            "NAVIG_SPEC_CACHE_MAX_ENTRIES",
            cache_max_entries,
            min_value=5,
            max_value=1000,
        ),
        "cache_ttl_sec": _env_float(
            "NAVIG_SPEC_CACHE_TTL_SEC",
            cache_ttl,
            min_value=1.0,
            max_value=3600.0,
        ),
    }

    live = None
    if _speculative_executor is not None:
        try:
            live = _speculative_executor.stats
        except Exception:
            live = None

    return {
        "enabled": enabled,
        "has_live_executor": _speculative_executor is not None,
        "effective": effective,
        "live": live,
    }
