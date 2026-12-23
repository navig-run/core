"""
navig.agent.plan_execute — Plan-Execute Agent Mode (MVP3 F-21).

Two-phase autonomous agent:
1. **Plan phase**: one LLM call asks for a structured JSON plan
   ``{steps: [{tool, args, reason}]}``.
2. **Approval gate**: show plan to user; require y/N confirmation
   (auto-approve with ``--yes``).
3. **Execute phase**: run each plan step as a tool call; on failure
   ask the LLM to revise remaining steps.
4. **Report phase**: generate final summary of what was done,
   success/failure per step, and cost summary.

Usage::

    from navig.agent.plan_execute import PlanExecuteAgent
    agent = PlanExecuteAgent(conversational_agent)
    result = await agent.run("restart nginx and verify health")
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig.platform.paths import config_dir

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────────

@dataclass
class PlanStep:
    """A single step in the execution plan."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    # Filled during execution
    status: str = "pending"  # pending | running | success | failed | skipped | denied
    output: str = ""
    error: str = ""
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "args": self.args,
            "reason": self.reason,
            "status": self.status,
            "output": self.output[:500] if self.output else "",
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }


@dataclass
class ExecutionPlan:
    """Structured plan produced by the planning phase."""

    task: str
    steps: list[PlanStep] = field(default_factory=list)
    created_at: str = ""
    total_elapsed_ms: float = 0.0

    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat()

    @property
    def succeeded(self) -> list[PlanStep]:
        return [s for s in self.steps if s.status == "success"]

    @property
    def failed(self) -> list[PlanStep]:
        return [s for s in self.steps if s.status == "failed"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task,
            "created_at": self.created_at,
            "total_elapsed_ms": round(self.total_elapsed_ms, 1),
            "steps": [s.to_dict() for s in self.steps],
            "summary": {
                "total": len(self.steps),
                "succeeded": len(self.succeeded),
                "failed": len(self.failed),
                "skipped": sum(1 for s in self.steps if s.status == "skipped"),
                "denied": sum(1 for s in self.steps if s.status == "denied"),
            },
        }


# ─────────────────────────────────────────────────────────────
# Planning prompt
# ─────────────────────────────────────────────────────────────

_PLAN_SYSTEM_PROMPT = """\
You are a planning assistant for the NAVIG DevOps agent.  Your job is to
produce a structured execution plan for the user's task.

You have access to these tools: {tool_names}

Respond with ONLY a JSON object in this exact format (no markdown, no explanation):

{{
  "steps": [
    {{
      "tool": "<tool_name>",
      "args": {{"<param>": "<value>", ...}},
      "reason": "Brief explanation of why this step is needed"
    }}
  ]
}}

Rules:
- Each step must use exactly one tool from the available list.
- Steps are executed sequentially in order.
- Keep the plan minimal — only include necessary steps.
- If the task doesn't require any tools, return {{"steps": []}}.
- Do NOT include commentary outside the JSON.
"""

_REVISE_PROMPT = """\
Step {step_num} failed.
Tool: {tool}
Error: {error}

Remaining steps in the original plan:
{remaining_json}

Revise the remaining steps to account for this failure.
Respond with ONLY a JSON object: {{"steps": [...]}}
If no further steps are possible, return {{"steps": []}}.
"""


# ─────────────────────────────────────────────────────────────
# PlanExecuteAgent
# ─────────────────────────────────────────────────────────────

class PlanExecuteAgent:
    """Two-phase plan-execute agent mode.

    Uses the ConversationalAgent's LLM client and tool registry for execution.
    """

    def __init__(self, conversational_agent: Any):
        self._agent = conversational_agent

    async def run(
        self,
        task: str,
        *,
        toolset: str | list[str] = "core",
        dry_run: bool = False,
        auto_approve: bool = False,
        max_retries: int = 1,
        max_steps: int | None = None,
    ) -> ExecutionPlan:
        """Run the full plan-execute cycle.

        Args:
            task:          Natural-language task description.
            toolset:       Toolset(s) to make available.
            dry_run:       If True, plan only — no execution.
            auto_approve:  If True, skip the user confirmation prompt.
            max_retries:   How many times to attempt LLM-driven plan revision
                           on step failure (default: 1).

        Returns:
            :class:`ExecutionPlan` with per-step results.
        """
        t0 = time.monotonic()

        # ── Phase 1: Plan ──
        plan = await self._plan(task, toolset=toolset)
        if not plan.steps:
            plan.total_elapsed_ms = (time.monotonic() - t0) * 1000
            logger.info("Plan-execute: empty plan for task %r", task)
            return plan

        # `navig agent plan --max-steps N` promised "maximum number of plan steps to
        # execute" and was never honoured -- the flag was parsed and never reached here.
        # The plan is made in full so the model reasons over the whole task, then cut;
        # the cut is logged because a truncated plan can be incoherent (a later step may
        # have depended on one that was dropped) and the user asked for it knowingly.
        if max_steps is not None and max_steps > 0 and len(plan.steps) > max_steps:
            logger.warning(
                "Plan-execute: --max-steps %d cut a %d-step plan; steps %d..%d will not run",
                max_steps, len(plan.steps), max_steps + 1, len(plan.steps),
            )
            plan.steps = plan.steps[:max_steps]

        if dry_run:
            plan.total_elapsed_ms = (time.monotonic() - t0) * 1000
            logger.info("Plan-execute: dry-run — %d steps planned", len(plan.steps))
            return plan

        # ── Phase 2: Approval ──
        if not auto_approve:
            approved = await self._request_approval(plan)
            if not approved:
                for step in plan.steps:
                    step.status = "skipped"
                plan.total_elapsed_ms = (time.monotonic() - t0) * 1000
                return plan

        # ── Phase 3: Execute ──
        await self._execute(
            plan, toolset=toolset, max_retries=max_retries, max_steps=max_steps
        )

        plan.total_elapsed_ms = (time.monotonic() - t0) * 1000

        # ── Phase 4: Save trace ──
        self._save_trace(plan)

        return plan

    # ── Phase 1: Planning ─────────────────────────────────

    async def _plan(
        self,
        task: str,
        toolset: str | list[str] = "core",
    ) -> ExecutionPlan:
        """Ask the LLM to produce a structured execution plan."""
        from navig.agent.agent_tool_registry import _AGENT_REGISTRY

        toolsets = [toolset] if isinstance(toolset, str) else list(toolset)
        tool_names = _AGENT_REGISTRY.available_names(toolsets=toolsets)

        system = _PLAN_SYSTEM_PROMPT.format(tool_names=", ".join(tool_names))

        plan_json = await self._llm_call(system, task)
        steps = self._parse_plan_json(plan_json)
        return ExecutionPlan(task=task, steps=steps)

    def _parse_plan_json(self, raw: str) -> list[PlanStep]:
        """Parse the LLM's JSON plan into PlanStep objects."""
        # Strip markdown fences if present
        text = raw.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            # Remove first and last fence lines
            lines = [ln for ln in lines if not ln.strip().startswith("```")]
            text = "\n".join(lines).strip()

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Plan-execute: failed to parse plan JSON: %s", text[:200])
            return []

        steps: list[PlanStep] = []
        for item in data.get("steps", []):
            if not isinstance(item, dict):
                continue
            steps.append(
                PlanStep(
                    tool=item.get("tool", ""),
                    args=item.get("args", {}),
                    reason=item.get("reason", ""),
                )
            )
        return steps

    # ── Phase 2: Approval ─────────────────────────────────

    async def _request_approval(self, plan: ExecutionPlan) -> bool:
        """Present the plan and ask for user confirmation.

        Fails CLOSED. Both branches used to return ``True``:

        * no TTY → "auto-approve". The gateway and every daemon-hosted caller are
          non-interactive by definition, so the one environment where nobody is
          watching was the one that approved itself.
        * any exception → "auto-approve". A failure to *ask* is not an answer.

        A caller that genuinely runs unattended says so explicitly with
        ``auto_approve=True`` (``navig agent plan --yes``), which skips this prompt —
        and still does not skip the per-tool interlock in :meth:`_execute`.
        """
        import sys

        try:
            from navig import console_helper as ch

            ch.info(f"Execution plan for: {plan.task}")
            for i, step in enumerate(plan.steps, 1):
                ch.dim(f"  {i}. \\[{step.tool}] {step.reason}")
                if step.args:
                    for k, v in step.args.items():
                        ch.dim(f"     {k}={v}")

            if not sys.stdin.isatty():
                ch.warning(
                    "Non-interactive session — cannot ask for plan approval. "
                    "Re-run with --yes to execute unattended (each tool is still "
                    "gated individually)."
                )
                return False

            answer = input("\nProceed with execution? [y/N] ").strip().lower()
            return answer in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            logger.info("Plan-execute: approval prompt cancelled — not executing")
            return False
        except Exception as exc:  # noqa: BLE001 — could not ask ⇒ not approved
            logger.error(
                "Plan-execute: could not present the plan for approval (%s) — "
                "refusing to execute",
                exc,
            )
            return False

    # ── Phase 3: Execution ────────────────────────────────

    async def _execute(
        self,
        plan: ExecutionPlan,
        toolset: str | list[str] = "core",
        max_retries: int = 1,
        max_steps: int | None = None,
    ) -> None:
        """Execute plan steps sequentially via the tool registry.

        ``max_steps`` bounds the TOTAL steps executed, revised plans included: a
        revision replaces the remaining steps, and without the cap a failure in step 1
        of a ``--max-steps 2`` run could execute a ten-step replacement.
        """
        cap = max_steps if max_steps is not None and max_steps > 0 else None
        from navig.agent.agent_tool_registry import _AGENT_REGISTRY, is_failure_result

        # Build vault injector for credential-secured tools (F-17)
        def _vault_injector(keys: list[str]) -> dict[str, str]:
            try:
                from navig.vault import get_vault
                v = get_vault()
                if v is not None:
                    return v.batch_get(keys)
            except Exception:
                pass
            return {}

        remaining = list(plan.steps)
        idx = 0

        while idx < len(remaining):
            step = remaining[idx]
            step.status = "running"
            logger.info("Plan-execute: step %d/%d — %s", idx + 1, len(remaining), step.tool)

            t0 = time.monotonic()

            # Per-tool approval interlock — FAIL CLOSED.
            #
            # The whole-plan prompt in phase 2 is a UX affordance, not the safety
            # boundary, and it cannot be one here for two reasons: it does not run at
            # all under `--yes`, and `_revise_plan` lets the LLM REPLACE the remaining
            # steps mid-run — so the operator approves plan A and plan B executes.
            # Gating each dispatch is what makes both cases safe, and it covers revised
            # steps for free because they re-enter this same loop.
            #
            # This is the same interlock `agent/conv/agent.py` applies; this third
            # dispatcher simply never had it.
            try:
                from navig.tools.approval import gate_agent_tool_call

                denial = await gate_agent_tool_call(
                    step.tool, parameters=step.args, reason="plan-execute"
                )
            except Exception as exc:  # noqa: BLE001 — interlock unavailable → deny
                logger.error(
                    "Plan-execute: approval interlock unavailable for %r"
                    " — failing closed: %s",
                    step.tool,
                    exc,
                )
                denial = f"[Denied: approval interlock unavailable for '{step.tool}']"

            if denial is not None:
                step.elapsed_ms = (time.monotonic() - t0) * 1000
                step.status = "denied"
                step.error = denial
                logger.warning(
                    "Plan-execute: step %d denied — %s", idx + 1, denial
                )
                # Remaining steps were planned assuming this one ran, so continuing
                # would execute them against a world that never changed. Stop and let
                # the operator decide, rather than half-applying a plan.
                for later in remaining[idx + 1:]:
                    later.status = "skipped"
                    later.error = "skipped — an earlier step was not approved"
                break

            try:
                # dispatch() is synchronous — run in executor to avoid blocking the event loop
                result_str = await asyncio.to_thread(
                    _AGENT_REGISTRY.dispatch,
                    step.tool,
                    step.args,
                    _vault_injector,
                )
                step.elapsed_ms = (time.monotonic() - t0) * 1000
                step.output = str(result_str)[:2000]

                # A tool that RAN and FAILED does not raise — `dispatch` returns
                # "[ERROR] …" (navig_run exit!=0, a failed db query or dump, a
                # permission-denied write). Marking that "success" put a green
                # tick on a failed live-infra step in the plan report AND skipped
                # the revision below, which only ever ran for raised failures.
                if is_failure_result(result_str):
                    step.status = "failed"
                    step.error = str(result_str)[:2000]
                    logger.warning(
                        "Plan-execute: step %d reported failure — %s", idx + 1, step.error
                    )
                    if max_retries > 0 and idx + 1 < len(remaining):
                        revised = await self._revise_plan(
                            idx + 1, step, remaining[idx + 1:], toolset
                        )
                        if revised:
                            remaining = (remaining[: idx + 1] + revised)[:cap]
                            max_retries -= 1
                else:
                    step.status = "success"

            except Exception as exc:
                step.elapsed_ms = (time.monotonic() - t0) * 1000
                step.status = "failed"
                step.error = str(exc)
                logger.warning("Plan-execute: step %d failed — %s", idx + 1, step.error)

                # Attempt revision of remaining steps
                if max_retries > 0 and idx + 1 < len(remaining):
                    revised = await self._revise_plan(
                        idx + 1, step, remaining[idx + 1:], toolset
                    )
                    if revised:
                        remaining = (remaining[: idx + 1] + revised)[:cap]
                        max_retries -= 1

            idx += 1

        # Update plan.steps with the (possibly revised) list
        plan.steps = remaining

    async def _revise_plan(
        self,
        failed_step_num: int,
        failed_step: PlanStep,
        remaining_steps: list[PlanStep],
        toolset: str | list[str],
    ) -> list[PlanStep] | None:
        """Ask the LLM to revise remaining steps after a failure."""
        remaining_json = json.dumps(
            [{"tool": s.tool, "args": s.args, "reason": s.reason} for s in remaining_steps],
            indent=2,
        )
        prompt = _REVISE_PROMPT.format(
            step_num=failed_step_num,
            tool=failed_step.tool,
            error=failed_step.error,
            remaining_json=remaining_json,
        )
        system = "You are a plan revision assistant. Revise the plan based on the failure."

        raw = await self._llm_call(system, prompt)
        revised = self._parse_plan_json(raw)
        if revised:
            logger.info("Plan-execute: revised %d remaining steps to %d", len(remaining_steps), len(revised))
        return revised or None

    # ── Phase 4: Trace persistence ────────────────────────

    def _save_trace(self, plan: ExecutionPlan) -> None:
        """Save the execution trace to ``.navig/plans/runs/{timestamp}.json``."""
        try:
            runs_dir = config_dir() / "plans" / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)

            ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            trace_path = runs_dir / f"{ts}.json"
            _tmp_trace: Path | None = None
            try:
                _fd_t, _tmp_t = tempfile.mkstemp(dir=runs_dir, suffix=".tmp")
                _tmp_trace = Path(_tmp_t)
                with os.fdopen(_fd_t, "w", encoding="utf-8") as _fh_t:
                    _fh_t.write(json.dumps(plan.to_dict(), indent=2, default=str))
                os.replace(_tmp_trace, trace_path)
                _tmp_trace = None
            finally:
                if _tmp_trace is not None:
                    _tmp_trace.unlink(missing_ok=True)
            logger.info("Plan-execute: trace saved to %s", trace_path)
        except Exception as exc:
            logger.debug("Plan-execute: failed to save trace — %s", exc)

    # ── LLM call helper ──────────────────────────────────

    async def _llm_call(self, system: str, user_message: str) -> str:
        """Make a single LLM call and return the text content."""
        try:
            from navig.llm.generate import run_llm

            # `run_llm(messages: list[dict[str, str]], …)` — it has no `system_prompt`
            # parameter and never did, so the previous call raised TypeError on every
            # invocation and the handler below turned that into an empty plan. The system
            # prompt goes in the message list, which is how every other caller does it.
            result = await asyncio.to_thread(
                run_llm,
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_message},
                ],
            )
            if result and hasattr(result, "content"):
                return result.content or ""
            return str(result) if result else ""
        except Exception as exc:
            logger.error("Plan-execute: LLM call failed — %s", exc)
            return '{"steps": []}'


# ─────────────────────────────────────────────────────────────
# Report generation
# ─────────────────────────────────────────────────────────────

def format_plan_report(plan: ExecutionPlan) -> str:
    """Format a human-readable report from a completed execution plan."""
    lines: list[str] = [
        "## Execution Report",
        f"**Task:** {plan.task}",
        f"**Started:** {plan.created_at}",
        f"**Total time:** {plan.total_elapsed_ms / 1000:.1f}s",
        "",
    ]

    for i, step in enumerate(plan.steps, 1):
        icon = {
            "success": "✅",
            "failed": "❌",
            "skipped": "⏭️",
            "pending": "⏳",
            "denied": "🚫",
        }.get(step.status, "❓")
        lines.append(f"{icon} **Step {i}** — `{step.tool}` ({step.status})")
        if step.reason:
            lines.append(f"   {step.reason}")
        if step.error:
            lines.append(f"   Error: {step.error}")
        if step.output:
            preview = step.output[:200].replace("\n", " ")
            lines.append(f"   Output: {preview}")
        lines.append(f"   Time: {step.elapsed_ms / 1000:.1f}s")
        lines.append("")

    summary = plan.to_dict()["summary"]
    lines.append(
        f"**Summary:** {summary['succeeded']}/{summary['total']} succeeded, "
        f"{summary['failed']} failed, {summary['denied']} denied, "
        f"{summary['skipped']} skipped"
    )
    return "\n".join(lines)
