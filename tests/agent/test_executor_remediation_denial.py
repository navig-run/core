"""A denied remediation step is final, exactly like a denied primary step.

The primary execution loop of ``TaskExecutor`` stops on ``PermissionError``, but the
self-reflection remediation loop only had ``except Exception`` — which also catches a
denial — so it slept and re-ran the step, re-prompting the operator up to
``_max_attempts`` times for an action they had just declined.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.agent.conv.executor import ExecutionStep, Task, TaskExecutor, TaskStatus


class _Registry:
    async def dispatch(self, action, params):
        return True, "ok"


@pytest.mark.asyncio
async def test_denied_remediation_step_is_not_retried(monkeypatch):
    gate_calls: list[str] = []

    async def gate(action, parameters=None, reason="", require_confirmation=False):
        gate_calls.append(action)
        # Approve the primary step; deny every remediation step.
        return None if len(gate_calls) == 1 else "[Denied: operator said no]"

    monkeypatch.setattr("navig.tools.approval.gate_agent_tool_call", gate, raising=False)
    # Reflection reports the goal missed with low confidence → remediation runs.
    monkeypatch.setattr(
        "navig.llm.generate.run_llm",
        lambda **kw: SimpleNamespace(content='{"achieved": false, "confidence": 0}'),
    )
    monkeypatch.setattr("navig.agent.judges.goal_achieved", lambda *a, **k: None)
    monkeypatch.setattr(
        "navig.agent.conv.planner.FallbackPlanner.plan",
        lambda self, goal: {
            "plan": [{"action": "bash_exec", "description": "rm the thing", "params": {}}]
        },
    )

    # After the planner import: planner reads the real registry at import time.
    monkeypatch.setattr(
        "navig.agent.action_registry.get_action_registry", lambda: _Registry()
    )

    async def _no_sleep(_delay):
        return None

    monkeypatch.setattr("navig.agent.conv.executor.asyncio.sleep", _no_sleep)

    executor = TaskExecutor(max_attempts=3)
    task = Task(
        id="t1",
        goal="fix the thing",
        status=TaskStatus.EXECUTING,
        plan=[ExecutionStep(action="probe", description="look", params={})],
    )
    await executor.execute(task)

    assert gate_calls == ["probe", "bash_exec"], (
        f"a denied remediation step was retried: {gate_calls}"
    )
    assert task.status == TaskStatus.FAILED
