"""`tools.require_confirmation` must put the tool to the operator, not just refuse it.

The live router answers a listed tool with NEEDS_CONFIRMATION, but the plan executor
handled only SUCCESS and NOT_FOUND and raised every other status as a retried
RuntimeError. Its approval gate used `needs_approval()`, which never read the list, so a
safe tool listed there was neither confirmed nor run: the operator was never asked and
the configured tool simply stopped working.
"""

from __future__ import annotations

import pytest

from navig.agent.conv.executor import ExecutionStep, Task, TaskExecutor, TaskStatus
from navig.tools import router as router_mod
from navig.tools.approval import (
    ApprovalDecision,
    ApprovalPolicy,
    get_approval_gate,
    set_approval_policy,
)
from navig.tools.router import (
    SafetyLevel,
    ToolDomain,
    ToolMeta,
    ToolRegistry,
    ToolRouter,
    ToolStatus,
)

TOOL = "probe_tool"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    set_approval_policy(ApprovalPolicy.CONFIRM_DESTRUCTIVE)
    ran: list[dict] = []

    def _handler(**kwargs):
        ran.append(kwargs)
        return "probed"

    reg = ToolRegistry()
    reg._initialized = True
    reg.register(
        ToolMeta(
            name=TOOL,
            domain=ToolDomain.GENERAL,
            description="a safe test tool",
            safety=SafetyLevel.SAFE,
            status=ToolStatus.AVAILABLE,
        ),
        handler=_handler,
    )
    router = ToolRouter(registry=reg, safety_policy={"require_confirmation": [TOOL]})
    monkeypatch.setattr(router_mod, "get_tool_router", lambda *a, **k: router)

    class _NoActions:
        @staticmethod
        async def dispatch(action, params):
            return False, None

    monkeypatch.setattr("navig.agent.action_registry.get_action_registry", lambda: _NoActions())
    yield ran
    set_approval_policy(ApprovalPolicy.CONFIRM_DESTRUCTIVE)


def _backend(decision: ApprovalDecision) -> list[str]:
    asked: list[str] = []

    async def _b(req) -> ApprovalDecision:
        asked.append(req.tool_name)
        return decision

    get_approval_gate().backend = _b
    return asked


def _task() -> Task:
    return Task(
        id="t1",
        goal="g",
        status=TaskStatus.EXECUTING,
        plan=[ExecutionStep(action=TOOL, description=TOOL, params={"q": "x"})],
    )


async def test_an_approved_confirmation_runs_the_tool(_setup) -> None:
    asked = _backend(ApprovalDecision.APPROVED)
    task = _task()

    await TaskExecutor(max_attempts=3).execute(task)

    assert asked == [TOOL], "the operator was never asked to confirm the listed tool"
    assert _setup == [{"q": "x"}], "approved, yet the router still refused the tool"
    assert task.status is TaskStatus.SUCCESS


async def test_a_denied_confirmation_is_a_denial_not_a_retry(_setup) -> None:
    asked = _backend(ApprovalDecision.DENIED)
    task = _task()

    await TaskExecutor(max_attempts=3).execute(task)

    assert asked == [TOOL], "a denial must be asked once, not re-asked per retry"
    assert _setup == []
    assert task.status is TaskStatus.FAILED


def test_the_router_names_the_tools_it_would_refuse() -> None:
    router = router_mod.get_tool_router()
    assert router.requires_confirmation(TOOL)
    assert not router.requires_confirmation("some_other_tool")
