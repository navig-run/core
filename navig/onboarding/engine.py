"""
OnboardingEngine — sequential step executor with resume semantics.

Design decisions:
- Steps are plain dataclasses + callables. No class hierarchy.
- Artifact written after EVERY step — crash recovery is free.
- Parallel execution is opt-in, strictly guarded by independent=True on BOTH steps.
- Engine never touches stdout — all output goes to the renderer via StepResult.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

PhaseLabel = Literal["bootstrap", "configuration"]
TierLabel = Literal["essential", "recommended", "optional"]

ARTIFACT_VERSION = 1
ARTIFACT_FILENAME = "onboarding.json"
ENGINE_VERSION = "2.0.0"

_log = logging.getLogger(__name__)

OnFailurePolicy = Literal["abort", "skip", "retry"]


def _is_click_abort(exc: BaseException) -> bool:
    """Return True when *exc* is the Abort Typer raises on Ctrl+C at a prompt.

    ``typer.Abort`` IS click's Abort on every Typer version — the separate ``click``
    distribution before 0.27, the vendored ``typer._click`` after — so this one check covers
    both, and it needs no ``click`` import: a fresh install has no ``click`` package at all
    (``tests/quality/test_no_direct_click_import.py`` enforces that, because a direct import
    raised ImportError there and every Ctrl+C became a generic failure instead of a cancel).

    A *different* click distribution installed alongside Typer raises its own Abort class,
    which NAVIG's prompts never raise; catching it would mean importing click directly again.
    """
    try:
        from typer import Abort
    except ImportError:  # pragma: no cover - typer is a hard dependency
        return False
    return isinstance(exc, Abort)


@dataclass
class StepResult:
    status: Literal["completed", "skipped", "failed"]
    output: dict
    duration_ms: int = 0
    error: str | None = None
    fix_hint: str | None = None


@dataclass
class StepRecord:
    """Serialisable record — written into onboarding.json."""

    id: str
    title: str
    status: Literal["completed", "skipped", "failed", "interrupted"]
    completed_at: str
    duration_ms: int
    output: dict
    error: str | None = None


def _verify_always_run() -> bool:
    """Default verify: step has no idempotency check — always execute."""
    return False


@dataclass
class OnboardingStep:
    """
    A single onboarding unit.

    `run` and `verify` are plain callables — trivially unit-testable.
    `verify` defaults to always-run (returns False = "not already done").
    `independent=True` permits parallel execution only when both steps in a
    pair declare it; the flag is explicit because parallelism bugs are silent.
    `phase` separates bootstrap (workspace/config/ssh) from configuration
    (ai-provider/vault/host/integrations) — Phase 2 steps are TTY-gated.
    """

    id: str
    title: str
    run: Callable[[], StepResult]
    verify: Callable[[], bool] = field(default_factory=lambda: _verify_always_run)
    on_failure: OnFailurePolicy = "abort"
    independent: bool = False
    phase: PhaseLabel = "bootstrap"
    tier: TierLabel = "essential"


@dataclass
class EngineConfig:
    navig_dir: Path
    node_name: str
    dry_run: bool = False
    no_genesis: bool = False
    reset: bool = False
    jump_to_step: str | None = None
    # Steps to run again although the artifact records them as handled. Unlike
    # ``reset`` this keeps every other record.
    rerun: frozenset[str] = frozenset()


@dataclass
class EngineState:
    """Full mutable state. Serialised to the artifact after each step."""

    version: int = ARTIFACT_VERSION
    node_id: str = ""
    started_at: str = ""
    completed_at: str = ""
    interrupted_at: str = ""
    engine_version: str = ENGINE_VERSION
    steps: list[StepRecord] = field(default_factory=list)


class OnboardingEngine:
    """
    Execute onboarding steps with resume semantics.

    The engine's only public method is run().
    All output is returned — never printed directly.
    The renderer decides how to display it.
    """

    def __init__(
        self,
        config: EngineConfig,
        steps: list[OnboardingStep],
        *,
        on_step_start: Callable[[OnboardingStep], None] | None = None,
    ) -> None:
        self._config = config
        self._steps = steps
        self._on_step_start = on_step_start
        self._artifact = config.navig_dir / ARTIFACT_FILENAME
        self._state = self._load_or_init_state()

    # ── Public ─────────────────────────────────────────────────────────────

    def run(self) -> EngineState:
        """
        Execute the step list. Returns final EngineState.

        verify() = True → skip silently (post-condition already holds).
        Artifact written after every step — crash mid-run is recoverable.
        """
        if self._config.dry_run:
            return self._dry_run()

        # True once we reach (or pass) the jump target; always True when no jump configured.
        reached_target = not bool(self._config.jump_to_step)

        try:
            for step in self._steps:
                if not reached_target:
                    if step.id == self._config.jump_to_step:
                        reached_target = True
                    else:
                        continue  # skip steps before the jump target

                # Always re-run a step the caller asked for by name, even if the
                # artifact marks it completed.
                requested = step.id in self._config.rerun or (
                    bool(self._config.jump_to_step)
                    and step.id == self._config.jump_to_step
                )
                # A resumed run skips what the operator already answered — a step they
                # chose to skip included, or resuming at the final review re-asked all
                # twelve optional questions. --reconfigure starts from a deleted
                # artifact and --provider jumps, so both still ask again.
                if not requested and self._already_handled(step.id):
                    continue

                t0 = time.monotonic()
                # On reset, or for a step the caller asked for: bypass verify, or
                # `navig init --provider` does nothing once a provider is set up.
                if self._config.reset or requested:
                    already_done = False
                else:
                    try:
                        already_done = step.verify()
                    except Exception:  # noqa: BLE001
                        already_done = False

                if already_done:
                    record = StepRecord(
                        id=step.id,
                        title=step.title,
                        status="skipped",
                        completed_at=_now(),
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        output={},
                    )
                    self._record(record)
                    continue

                if self._on_step_start is not None:
                    try:
                        self._on_step_start(step)
                    except Exception:  # noqa: BLE001
                        pass
                result = self._execute(step)
                self._apply_retroactive_updates(result)
                record = StepRecord(
                    id=step.id,
                    title=step.title,
                    status=result.status,
                    completed_at=_now(),
                    duration_ms=result.duration_ms,
                    output=result.output,
                    error=result.error,
                )
                self._record(record)

                if result.status == "failed" and step.on_failure == "abort":
                    self._state.completed_at = _now()
                    self._state.interrupted_at = ""
                    self._write_artifact()
                    return self._state
        except KeyboardInterrupt:
            self._state.interrupted_at = _now()
            self._state.completed_at = ""
            self._write_artifact()
            return self._state

        self._state.completed_at = _now()
        self._state.interrupted_at = ""
        self._write_artifact()
        return self._state

    def execute_single(self, step: OnboardingStep) -> tuple[bool, StepResult]:
        """
        Execute one step and record it.  Returns (was_skipped_by_verify, result).
        Used by the live-output CLI driver.
        """
        t0 = time.monotonic()
        # On reset: always re-execute regardless of verify() result.
        if self._config.reset:
            already_done = False
        else:
            try:
                already_done = step.verify()
            except Exception:  # noqa: BLE001
                already_done = False

        if already_done:
            record = StepRecord(
                id=step.id,
                title=step.title,
                status="skipped",
                completed_at=_now(),
                duration_ms=int((time.monotonic() - t0) * 1000),
                output={},
            )
            self._record(record)
            result = StepResult(
                status="skipped", output={}, duration_ms=record.duration_ms
            )
            return True, result

        result = self._execute(step)
        result_duration = result.duration_ms
        self._apply_retroactive_updates(result)
        record = StepRecord(
            id=step.id,
            title=step.title,
            status=result.status,
            completed_at=_now(),
            duration_ms=result_duration,
            output=result.output,
            error=result.error,
        )
        self._record(record)
        return False, result

    def already_completed(self, step_id: str) -> bool:
        return self._already_completed(step_id)

    def finalize(self) -> EngineState:
        self._state.completed_at = _now()
        self._write_artifact()
        return self._state

    # ── Private ────────────────────────────────────────────────────────────

    def _execute(self, step: OnboardingStep) -> StepResult:
        t0 = time.monotonic()
        try:
            result = step.run()
            result.duration_ms = int((time.monotonic() - t0) * 1000)
            return result
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            # click.exceptions.Abort (RuntimeError subclass) is raised when
            # click/typer intercepts Ctrl+C in a prompt. Treat it like a real
            # KeyboardInterrupt so the engine's interrupt handler fires.
            # Ctrl+D / a closed stdin arrives as the same Abort, and pausing is right
            # there too: treating it as "no answer" would record every remaining step
            # as skipped, and a finished setup never asks again.
            if _is_click_abort(exc):
                raise KeyboardInterrupt from exc
            if step.on_failure == "retry":
                time.sleep(2)
                try:
                    result = step.run()
                    result.duration_ms = int((time.monotonic() - t0) * 1000)
                    return result
                except KeyboardInterrupt:
                    raise
                except Exception as exc2:  # noqa: BLE001
                    if _is_click_abort(exc2):
                        raise KeyboardInterrupt from exc2
                    return StepResult(
                        status="failed",
                        output={},
                        duration_ms=int((time.monotonic() - t0) * 1000),
                        error=str(exc2),
                    )
            elif step.on_failure == "skip":
                return StepResult(
                    status="skipped",
                    output={},
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    error=str(exc),
                )
            else:
                return StepResult(
                    status="failed",
                    output={},
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    error=str(exc),
                )

    def _dry_run(self) -> EngineState:
        for step in self._steps:
            self._state.steps.append(
                StepRecord(
                    id=step.id,
                    title=step.title,
                    status="skipped",
                    completed_at="",
                    duration_ms=0,
                    output={"dry_run": "true"},
                )
            )
        return self._state

    def _already_completed(self, step_id: str) -> bool:
        return any(
            r.id == step_id and r.status == "completed" for r in self._state.steps
        )

    def _already_handled(self, step_id: str) -> bool:
        return any(
            r.id == step_id and r.status in ("completed", "skipped") for r in self._state.steps
        )

    def _apply_retroactive_updates(self, result: StepResult) -> None:
        """Apply retroactive step-record updates emitted by a step.

        A step may include ``_retroactiveUpdates`` in its output dict to signal
        that an earlier step's recorded status should be revised — for example,
        ``runtime-secrets`` importing an AI-provider key should promote the
        ``ai-provider`` step from ``skipped`` to ``completed``.

        The field is consumed and removed from the output before it is persisted
        to the artifact so only meaningful data is stored.  This method must be
        called before ``result.output`` is read by the caller (the run loop
        always calls this immediately after ``_execute``).

        Promotion-only policy: updates only apply when the existing record is
        NOT already ``completed``.  A later step can never downgrade a step that
        successfully ran.
        """
        updates = result.output.pop("_retroactiveUpdates", [])
        if not updates:
            return
        changed = False
        for upd in updates:
            upd_id = upd.get("id")
            new_status = upd.get("status")
            if not upd_id or not new_status:
                continue
            for i, rec in enumerate(self._state.steps):
                # Only promote; never downgrade a step that already completed.
                if rec.id == upd_id and rec.status != "completed":
                    self._state.steps[i] = StepRecord(
                        id=rec.id,
                        title=rec.title,
                        status=new_status,
                        completed_at=rec.completed_at,
                        duration_ms=rec.duration_ms,
                        output={**rec.output, **upd.get("output", {})},
                        error=rec.error,
                    )
                    changed = True
                    break
        if changed:
            self._write_artifact()

    def _record(self, record: StepRecord) -> None:
        """Replace any existing record for this step ID, then flush immediately."""
        self._state.steps = [r for r in self._state.steps if r.id != record.id]
        self._state.steps.append(record)
        self._write_artifact()

    def _write_artifact(self) -> None:
        self._config.navig_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self._state.version,
            "nodeId": self._state.node_id,
            "startedAt": self._state.started_at,
            "completedAt": self._state.completed_at,
            "interruptedAt": self._state.interrupted_at,
            "engineVersion": self._state.engine_version,
            "steps": [asdict(s) for s in self._state.steps],
        }
        data = json.dumps(payload, indent=2, ensure_ascii=False)
        # Atomic write: a crash mid-write leaves the previous checkpoint intact
        # rather than producing a corrupt artifact that wipes all progress.
        tmp_path: Path | None = None
        try:
            fd, tmp = tempfile.mkstemp(
                dir=self._config.navig_dir, suffix=".tmp"
            )
            tmp_path = Path(tmp)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp_path, self._artifact)
            tmp_path = None  # replaced successfully
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _load_or_init_state(self) -> EngineState:
        if self._config.reset and self._artifact.exists():
            self._artifact.unlink()

        if self._artifact.exists():
            try:
                raw = json.loads(self._artifact.read_text(encoding="utf-8"))
                state = EngineState(
                    version=raw.get("version", ARTIFACT_VERSION),
                    node_id=raw.get("nodeId", ""),
                    started_at=raw.get("startedAt", ""),
                    completed_at=raw.get("completedAt", ""),
                    interrupted_at=raw.get("interruptedAt", ""),
                    engine_version=raw.get("engineVersion", ENGINE_VERSION),
                )
                state.steps = [StepRecord(**s) for s in raw.get("steps", [])]
                return state
            except Exception as _e:
                _log.debug("onboarding artifact read failed, starting fresh: %s", _e)

        return EngineState(started_at=_now())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
