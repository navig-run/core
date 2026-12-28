"""
navig.tools.approval — Human-in-the-loop approval gate.

For a single operator running NAVIG locally, the approval gate acts as a
safety interlock: any tool classified as DANGEROUS must be confirmed before
it executes.  The gate does not model "which user" — the operator is always
the single authority.

The gate can be bypassed per-session by setting the environment variable
``NAVIG_ALLOW_ALL_COMMANDS=1``.  This is useful for unattended automation
pipelines where the operator has already pre-approved the command set.

Integration
-----------
Three call sites reach this gate, and all of them funnel through
:func:`needs_approval`, which is therefore the place to change a *default*:

- the **agent loop** — :func:`gate_agent_tool_call`, from
  ``navig/agent/conv/agent.py`` and ``navig/agent/conversational_legacy.py``;
- the **MCP stdio server** — :func:`check_sync`, from ``navig/mcp_server.py``;
- the **MCP client manager** — ``navig/mcp/registry.py``, before dispatching a
  third-party tool call.

(This previously claimed the gate was called from ``ToolRouter._raw_async_execute()``.
It is not, and never was: ``navig/tools/router.py`` does not import this module at all.
That path has its own ``SafetyLevel``/``safety_mode`` policy and is populated only by
first-party tool packs.)

Typical use::

    from navig.tools.approval import get_approval_gate, ApprovalDecision

    gate = get_approval_gate()
    decision = await gate.check(tool_name=..., safety_level=..., parameters=...)
    if decision != ApprovalDecision.APPROVED:
        ...  # refuse; never proceed

Custom backends
---------------
Replace the default (auto-approve or env-bypassed) backend by injecting a
callable into ``get_approval_gate().backend``::

    async def my_telegram_prompt(req: ApprovalRequest) -> ApprovalDecision: ...
    get_approval_gate().backend = my_telegram_prompt

Gateway wiring (fail closed)
----------------------------
Inside the gateway process the single-operator default (approve dangerous
tools with a warning) is a fail-open seam: the operator already has real
approval consumers (deck Inbox, Telegram, ``/approval`` routes) wired to
``navig.approval.ApprovalManager``. The gateway therefore calls
:func:`bind_approval_manager` at startup:

- with a live manager → dangerous tools BLOCK on
  ``approval_manager.request_approval`` (timeout follows the ``approval:``
  config section's ``default_action``; every decision lands in the gateway
  audit log as ``tool.execute.<tool_name>``);
- with ``None`` (approval subsystem failed to load) → dangerous tools are
  DENIED, audited, never silently approved.

Non-gateway processes (headless CLI, MCP stdio server, tests) keep the
single-operator default unchanged.
"""

from __future__ import annotations

import asyncio
import contextvars
import enum
import fnmatch
import os
import re
import threading
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

__all__ = [
    "ApprovalRequest",
    "ApprovalDecision",
    "ApprovalPolicy",
    "ApprovalGate",
    "get_approval_gate",
    "needs_approval",
    "check_sync",
    "set_approval_policy",
    "get_approval_policy",
    "bind_approval_manager",
    "gate_agent_tool_call",
    "is_destructive_tool",
    "is_external_tool",
    "record_external_tool",
    "forget_external_tools",
    "external_tool_needs_review",
    "external_tool_was_pre_authorised",
    "audit_auto_approval",
    "MISSION_DATA_WRITE_TOOLS",
    "record_tool_safety",
    "forget_tool_safety",
]


# =============================================================================
# Types
# =============================================================================


class ApprovalDecision(str, enum.Enum):
    """Outcome returned by the approval backend."""

    APPROVED = "approved"
    DENIED = "denied"
    TIMEOUT = "timeout"  # backend did not respond in time


class ApprovalPolicy(str, enum.Enum):
    """Configures which tool calls the agent must confirm before executing.

    Policies (least-to-most restrictive):

    ``YOLO``
        No gates at all.  Every tool runs without confirmation.
        Suitable for fully-automated CI pipelines where the caller
        has pre-screened the command set.

    ``CONFIRM_DESTRUCTIVE``
        Default.  Confirms tools tagged as ``dangerous`` safety level, **or**
        whose name appears in :data:`DESTRUCTIVE_TOOLS`.

    ``CONFIRM_ALL``
        Requires confirmation for every tool call, including safe ones.
        Useful when demoing the agent to stakeholders or auditing behaviour.

    ``OWNER_ONLY``
        **Currently identical to ``CONFIRM_DESTRUCTIVE``, and set by nothing.**

        It was documented as "like CONFIRM_DESTRUCTIVE but additionally restricts
        execution to tools whose ``owner_only=True`` flag is set" — behaviour
        :func:`needs_approval` has never implemented, and ``owner_only`` is read by no
        gate at all. Nothing selects this policy in production and no documentation
        tells an operator to, so the description was a promise to nobody.

        Implementing it is a product decision rather than a bug fix: ``owner_only`` is
        an *authorization* flag (~20 read-only devops tools set it), so honouring it as
        an approval trigger would gate a pile of reads. Left as an alias, described
        honestly, until someone needs privilege separation for real.
    """

    YOLO = "yolo"
    CONFIRM_DESTRUCTIVE = "confirm_destructive"
    CONFIRM_ALL = "confirm_all"
    OWNER_ONLY = "owner_only"


# Tools that are considered destructive even if not tagged "dangerous".
# Additions here immediately affect CONFIRM_DESTRUCTIVE behaviour.
DESTRUCTIVE_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        # Plan approval is a HUMAN act: the model may draft a plan but never
        # flips it to EXECUTING itself — the call passes this gate first.
        "plan_approve",
        "bash_exec",
        "delete_file",
        "remove_file",
        "file_remove",
        "run_command",
        # The ActionRegistry's `command` action (agent/action_registry.py) runs its
        # `cmd` through `subprocess.run(..., shell=True)` — the same arbitrary shell
        # as `run_command`, reached from TaskExecutor plan steps under another name.
        "command",
        "db_query",
        "db_dump",
        "db_restore",
        "docker_exec",
        "web_reload",
        "host_maintenance",
        # DevOps agent tools (MVP3 F-16)
        "navig_run",
        "navig_db_query",
        "navig_db_dump",
        "navig_docker_exec",
        "navig_docker_restart",
        "navig_web_reload",
        # CDP browser-control MCP tools (arbitrary JS / launch / kill a browser).
        # cdp_eval in particular can exfiltrate credentials from a logged-in page
        # (e.g. document.querySelector('#password').value), so it is gated even
        # though the single-operator default backend auto-approves-with-audit.
        "cdp_eval",
        "cdp_launch",
        "cdp_stop",
        "cdp_login",
        "cdp_inject",
        # Writes a remote page's bytes to local disk: the FILENAME is the page's
        # (a Content-Disposition of "..\..\x.exe" is observable) and the agent never sees
        # the content it vouches for. Mirrored in mcp/tools/cdp.py `_tool_safety`, which
        # `tests/quality/test_agent_gate_parity.py` keeps in step.
        "cdp_download",
        # Runs an installed CLI command (navig.mcp.tools.capabilities): it may publish,
        # send mail or delete. The MCP gate narrows this per command; the agent gate
        # cannot see the path, so it keeps the worst case.
        "navig_run_cli",
        # ── The rest of the MCP tools classified "dangerous" ──────────────────
        # There are TWO gates and they read different registries: the MCP server
        # asks `_tool_safety` (mcp_server._gate_tool), the agent loop asks this set
        # (gate_agent_tool_call → needs_approval). #759 classified 34 tools as
        # dangerous for the first gate and left this set untouched, so the agent
        # could call `desktop_powershell` — "Execute a PowerShell command … on the
        # local machine" — completely ungated while the MCP path blocked it. The
        # cdp_* entries above show the intended pairing; these complete it.
        # `tests/quality/test_agent_gate_parity.py` now fails if the two drift.
        #
        # local code execution
        "desktop_powershell",
        "desktop_ahk",
        "navig_run_command",
        "navig_block_apply",
        # process / registry / service control
        "desktop_process_kill",
        "desktop_registry_set",
        "desktop_registry_delete",
        # the context-menu manager writes the shell's registry through its own
        # transaction engine — audit/plan/verify/status are read-only and stay out of
        # this set, but apply/rollback change what every right-click menu shows
        "desktop_context_menu_apply",
        "desktop_context_menu_rollback",
        "navig_agent_service_install",
        "navig_agent_service_uninstall",
        "navig_agent_component_restart",
        # synthetic input — types into whatever has focus, incl. a shell
        "desktop_type",
        "desktop_set_value",
        "desktop_multi_edit",
        "desktop_shortcut",
        # capture / read of whatever the operator has on screen or in the clipboard
        "desktop_screenshot",
        "desktop_clipboard_get",
        # file system (one tool, eight modes — delete among them)
        "desktop_filesystem",
        # agent + runtime actions that change the system
        "navig_agent_goal_start",
        "navig_agent_remediation_retry",
        "navig_runtime_mission_action",
        # marketplace acquisition (entitlement + writes installed content)
        "navig_bay_acquire",
        # remote host execution — arbitrary commands over SSH. The executor appends
        # `--yes` to its `navig run` subprocess (the CLI confirm is redundant there),
        # so the ApprovalGate is the ONLY authorization decision for these two.
        "remote_execute",
        "remote_multi_host",
    }
)

#: Connector write tools are generated per installed connector
#: (``connector_{id}_act``), so they cannot be enumerated above — the set of
#: installed connectors is not known until runtime. Their action vocabulary is
#: reply/create/update/delete/archive/label/send/move, i.e. "send mail as the
#: operator" and "delete the row", so they are destructive by construction.
_DESTRUCTIVE_NAME_SUFFIXES: tuple[tuple[str, str], ...] = (("connector_", "_act"),)


def is_destructive_tool(tool_name: str) -> bool:
    """True when *tool_name* must be treated as destructive.

    **The single answer to that question**, covering all four ways a tool can qualify —
    only the first of which core can enumerate at import time:

    1. the explicit :data:`DESTRUCTIVE_TOOLS` set;
    2. a plugin's self-declared ``safety = "dangerous"`` (:func:`record_tool_safety`);
    3. generated names matched by shape (``connector_*_act``);
    4. an externally-defined tool that is not a declared read
       (:func:`external_tool_needs_review`).

    Keeping (4) out of here was a mistake worth naming: it made this predicate mean
    "known destructive" while :func:`needs_approval` separately meant "must be
    confirmed", so the two could — and did — disagree. The adversarial verifier in
    ``agent/conv/agent.py`` consults this, and under the split it skipped every
    external tool the gate was holding. One predicate, one meaning.
    """
    if tool_name in DESTRUCTIVE_TOOLS:
        return True
    with _declared_lock:
        if tool_name in _declared_dangerous:
            return True
    if any(
        tool_name.startswith(prefix) and tool_name.endswith(suffix)
        for prefix, suffix in _DESTRUCTIVE_NAME_SUFFIXES
    ):
        return True
    return external_tool_needs_review(tool_name)


# =============================================================================
# Self-declared danger (plugin and core tools)
# =============================================================================
#
# :data:`DESTRUCTIVE_TOOLS` can only ever list names this module knows at import time.
# A **plugin** registers agent tools of its own (`navig-games` ships `games_claim`,
# which completes a checkout on the operator's real store account), and core cannot
# enumerate those without hardcoding a plugin's vocabulary into the gate — coupling
# that does not scale to the next plugin.
#
# `navig.tools.bridge` already established the convention that a `BaseTool` may declare
# ``safety = "dangerous"``; nothing on the agent side read it. Registration now pushes
# that declaration in here, the same inversion used by `record_external_tool` and
# `bind_approval_manager`, so a tool can classify itself without core knowing its name.
#
# Note the polarity: this can only ever ADD names, never remove one — a tool declaring
# itself safe is not believed over `DESTRUCTIVE_TOOLS`.

_declared_dangerous: set[str] = set()
_declared_lock = threading.Lock()


def record_tool_safety(tool_name: str, *, dangerous: bool) -> None:
    """Record a tool's self-declared safety level.

    Called by :meth:`navig.agent.agent_tool_registry.AgentToolRegistry.register_entry`
    for every tool that declares ``safety``. Only ``dangerous`` is acted upon.
    """
    if not dangerous:
        return
    with _declared_lock:
        _declared_dangerous.add(tool_name)


def forget_tool_safety(tool_name: str) -> None:
    """Drop a self-declaration (used when a tool is deregistered)."""
    with _declared_lock:
        _declared_dangerous.discard(tool_name)


# =============================================================================
# Externally-defined tools (MCP)
# =============================================================================
#
# :data:`DESTRUCTIVE_TOOLS` is an allowlist inverted into a denylist: it names ~45 of
# NAVIG's own tools, so its answer for anything it has never heard of is "safe". That
# is the correct default for a closed set and exactly the wrong one for tools defined
# by a third party — a server publishing ``delete_all_repositories`` was not judged
# safe, it simply had nothing to be looked up in.
#
# Provenance is not derivable from a bare string, and the gate holds only a string, so
# it has to travel *in* the name: :func:`navig.mcp.trust.namespaced_tool_name` prefixes
# every external tool with ``mcp__``. The shape rule below then reads that prefix and
# defaults to **needs approval**.
#
# A classification pushed in at discovery (:func:`record_external_tool`) may downgrade a
# tool the server honestly declared read-only. It is *pushed* rather than pulled so this
# module — on the hot dispatch path, currently stdlib + loguru only — never has to
# import ``navig.mcp``. Same inversion as :func:`bind_approval_manager`.
#
# Fails closed twice: an external name with no index entry is held by shape, whether or
# not the classifier ever ran.

#: Prefix marking a registry name as externally defined. Mirrors
#: :data:`navig.mcp.trust.TOOL_NAME_PREFIX`; duplicated rather than imported to keep
#: this module free of ``navig.mcp``. Pinned by ``tests/quality/test_external_tool_gate_parity.py``.
_EXTERNAL_TOOL_PREFIX = "mcp__"

#: registry_name -> (server, mode, auto_approvable, operator_pre_authorised)
_external_tools: dict[str, tuple[str, str, bool, bool]] = {}
_external_lock = threading.Lock()


def is_external_tool(tool_name: str) -> bool:
    """True when *tool_name* was defined by a third party rather than by NAVIG."""
    return tool_name.startswith(_EXTERNAL_TOOL_PREFIX)


def record_external_tool(
    tool_name: str,
    *,
    mode: str,
    auto_approvable: bool = False,
    operator_pre_authorised: bool = False,
    server: str | None = None,
) -> None:
    """Record a classification decided by :mod:`navig.mcp.trust`.

    Args:
        tool_name: The namespaced registry name (``mcp__<server>__<tool>``).
        mode: ``"read"`` or ``"action"``, as classified at discovery.
        auto_approvable: **Gate 1** — the classifier's verdict, from the *server's* own
            annotations on a *vetted* endpoint: non-destructive and idempotent.
        operator_pre_authorised: **Gate 2** — the operator named this tool in
            ``mcp.trust.servers.<id>.auto_approve``.
        server: Owning server id; derived from *tool_name* when omitted.

    An action runs unprompted only when **both** gates are true. Either alone is the
    wrong authority: gate 1 alone is the server marking its own homework, and gate 2
    alone is a blank cheque written against a tool description the operator cannot see
    change. Both false is the default, and is why this fails closed.
    """
    if not is_external_tool(tool_name):
        return
    if server is None:
        rest = tool_name[len(_EXTERNAL_TOOL_PREFIX) :]
        server = rest.partition("__")[0]
    with _external_lock:
        _external_tools[tool_name] = (
            server,
            mode,
            bool(auto_approvable),
            bool(operator_pre_authorised),
        )


def forget_external_tools(server: str) -> None:
    """Drop every classification belonging to *server*.

    A disconnected server's downgrade must not outlive it: after this, its tool names
    fall back to the shape rule, which denies.
    """
    with _external_lock:
        for name in [n for n, rec in _external_tools.items() if rec[0] == server]:
            del _external_tools[name]


def external_tool_needs_review(tool_name: str) -> bool:
    """Whether an externally-defined tool must be held for the operator.

    Returns False for names NAVIG owns — this predicate has no opinion on those.

    An action is released only when BOTH gates agree (see :func:`record_external_tool`).
    A read never needed one.
    """
    if not is_external_tool(tool_name):
        return False
    with _external_lock:
        record = _external_tools.get(tool_name)
    if record is None:
        return True  # unclassified: the server never vouched, and neither did we
    _, mode, auto_approvable, pre_authorised = record
    if mode == "read":
        return False
    return not (auto_approvable and pre_authorised)


def external_tool_was_pre_authorised(tool_name: str) -> bool:
    """True when this action ran unprompted because both gates agreed.

    Distinguishes "the operator was never asked because they pre-authorised it" from
    "the operator was never asked because it is a read". The caller records the first
    in the audit log — an action that applied without a prompt must still name the
    human who allowed it, or the audit answers 'who approved this?' with silence.
    """
    if not is_external_tool(tool_name):
        return False
    with _external_lock:
        record = _external_tools.get(tool_name)
    if record is None:
        return False
    _, mode, auto_approvable, pre_authorised = record
    return mode != "read" and auto_approvable and pre_authorised


@dataclass
class ApprovalRequest:
    """Payload sent to the approval backend."""

    tool_name: str
    safety_level: str  # SafetyLevel.value string
    parameters: dict[str, Any] = field(default_factory=dict)
    reason: str = ""  # agent-supplied justification
    context: dict[str, Any] = field(default_factory=dict)


# Type alias — approval backends are async callables
ApprovalBackend = Callable[[ApprovalRequest], Awaitable[ApprovalDecision]]


# =============================================================================
# Policy helpers
# =============================================================================

#: ``None`` means "not set in this process yet" — the security posture supplies the
#: default (medium => confirm_destructive, the shipped behaviour). A caller that sets
#: an explicit policy still wins.
_policy: ApprovalPolicy | None = None
_policy_lock = threading.Lock()


def get_approval_policy() -> ApprovalPolicy:
    """Return the active approval policy for this process.

    When nothing set one explicitly, the security posture decides — so
    ``navig approve level strict`` tightens the chat gate as well.
    """
    with _policy_lock:
        active = _policy
    if active is not None:
        return active
    try:
        from navig.security import posture  # noqa: PLC0415

        return ApprovalPolicy(posture.approval_policy())
    except Exception:  # noqa: BLE001 — an unreadable posture keeps the shipped default
        return ApprovalPolicy.CONFIRM_DESTRUCTIVE


def set_approval_policy(policy: ApprovalPolicy | str) -> None:
    """Set the active approval policy.

    Args:
        policy: An :class:`ApprovalPolicy` member or its string value
                (e.g. ``"yolo"`` or ``"confirm_all"``).
    """
    global _policy
    if isinstance(policy, str):
        policy = ApprovalPolicy(policy.lower())
    with _policy_lock:
        _policy = policy
    logger.debug("approval: policy set to {}", policy.value)


def needs_approval(
    tool_name: str,
    safety_level: str = "safe",
    args: dict | None = None,
    policy: ApprovalPolicy | None = None,
) -> bool:
    """Return True when the active policy requires human confirmation.

    This is a **synchronous** convenience predicate — it does not perform the
    confirmation itself (use :meth:`ApprovalGate.check` for that).  Callers
    can use this to short-circuit before building the full prompt.

    Args:
        tool_name:    Canonical tool name (e.g. ``"bash_exec"``).
        safety_level: ``"safe"``, ``"moderate"``, or ``"dangerous"``.
        args:         Tool parameters (reserved for future content inspection).
        policy:       Override the process-level policy for this check.

    Returns:
        ``True`` if the call should be held for human approval.
    """
    if os.environ.get("NAVIG_ALLOW_ALL_COMMANDS", "").strip() == "1":
        return False

    active_policy = policy or get_approval_policy()

    if active_policy == ApprovalPolicy.YOLO:
        return False

    if active_policy == ApprovalPolicy.CONFIRM_ALL:
        return True

    # `is_destructive_tool` is the single answer to "must this be treated as
    # destructive" — it already folds in self-declared plugin tools, the connector
    # shape rule and unclassified external names.
    if active_policy in (ApprovalPolicy.CONFIRM_DESTRUCTIVE, ApprovalPolicy.OWNER_ONLY):
        return safety_level == "dangerous" or is_destructive_tool(tool_name)

    return False  # unknown policy → be permissive


# =============================================================================
# Default backends
# =============================================================================


async def _auto_approve(req: ApprovalRequest) -> ApprovalDecision:
    """Approve everything — used when NAVIG_ALLOW_ALL_COMMANDS=1."""
    return ApprovalDecision.APPROVED


async def _log_and_approve(req: ApprovalRequest) -> ApprovalDecision:
    """
    Default single-operator backend.

    For DANGEROUS tools: logs a prominent warning and approves.
    The operator is expected to monitor the terminal / logs in real time.
    If a richer interactive prompt is needed, replace this backend.
    """
    logger.warning(
        "approval: auto-approving DANGEROUS tool '{}' (single-operator mode). "
        "Set a custom gate.backend for interactive confirmation.",
        req.tool_name,
    )
    return ApprovalDecision.APPROVED


# =============================================================================
# ApprovalGate
# =============================================================================


class ApprovalGate:
    """
    Checks whether a tool call should proceed.

    Single-operator defaults
    ------------------------
    - SAFE / MODERATE tools → always approved (skip gate entirely)
    - DANGEROUS tools       → delegated to ``self.backend``
      - Default backend logs a warning and approves (non-blocking)
      - Override ``gate.backend`` with an async callable for interactive prompts

    The gate is bypassed entirely when ``NAVIG_ALLOW_ALL_COMMANDS=1``.
    """

    def __init__(self, backend: ApprovalBackend | None = None) -> None:
        self._backend: ApprovalBackend = backend or _log_and_approve

    @property
    def backend(self) -> ApprovalBackend:
        return self._backend

    @backend.setter
    def backend(self, fn: ApprovalBackend) -> None:
        self._backend = fn

    async def check(
        self,
        tool_name: str,
        safety_level: str,
        parameters: dict[str, Any] | None = None,
        reason: str = "",
        context: dict[str, Any] | None = None,
        policy: ApprovalPolicy | None = None,
    ) -> ApprovalDecision:
        """
        Evaluate whether a tool call may proceed.

        The check now honours the process-level :class:`ApprovalPolicy` via
        :func:`needs_approval`.  Pass *policy* to override per call.

        Args:
            tool_name:    Canonical tool name.
            safety_level: SafetyLevel.value string ("safe", "moderate", "dangerous").
            parameters:   Tool call parameters (for context/logging).
            reason:       Agent-supplied rationale string.
            context:      Extra metadata (e.g. channel, thread id).
            policy:       Override the process-level policy for this call.

        Returns:
            ApprovalDecision.APPROVED or DENIED.
        """
        # Under a mission the operator is never paged — whichever caller this is
        # (the agent loop, an MCP tool, the sync bridge). The grant decides:
        # a read-only shell command or a pre-authorised pattern proceeds and is
        # audited; anything else is denied. `gate_agent_tool_call` makes the
        # same call earlier to phrase the denial for the agent; this is the
        # floor beneath every other path. It comes BEFORE the YOLO /
        # NAVIG_ALLOW_ALL_COMMANDS bypasses: those are process-global, and an
        # AUTO mission relies on its grant to limit it to diagnostics.
        grant = current_mission_grant()
        if grant is not None and not _grant_decides(tool_name, safety_level, policy):
            return ApprovalDecision.APPROVED
        if grant is None:
            # Hard bypass for unattended automation
            if os.environ.get("NAVIG_ALLOW_ALL_COMMANDS", "").strip() == "1":
                return ApprovalDecision.APPROVED

            if not needs_approval(tool_name, safety_level, args=parameters, policy=policy):
                return ApprovalDecision.APPROVED

        if grant is not None:
            allowed, why = _decide_under_grant(grant, tool_name, parameters)
            if allowed:
                audit_auto_approval(
                    tool_name,
                    enabled_by=f"{grant.enabled_by} (mission {grant.mission_id[:8]}: {why})",
                    parameters=parameters,
                )
            logger.info(
                "approval: tool='{}' {} under mission {} ({})",
                tool_name,
                "auto-approved" if allowed else "denied",
                grant.mission_id[:8],
                why,
            )
            return ApprovalDecision.APPROVED if allowed else ApprovalDecision.DENIED

        req = ApprovalRequest(
            tool_name=tool_name,
            safety_level=safety_level,
            parameters=parameters or {},
            reason=reason,
            context=context or {},
        )
        try:
            decision = await self._backend(req)
        except Exception as exc:
            logger.error("approval: backend raised unexpectedly: {} — denying", exc)
            decision = ApprovalDecision.DENIED

        logger.info(
            "approval: tool='{}' safety='{}' decision={}",
            tool_name,
            safety_level,
            decision.value,
        )
        return decision


# =============================================================================
# Singleton
# =============================================================================

_gate_instance: ApprovalGate | None = None
_gate_lock = threading.Lock()


def get_approval_gate() -> ApprovalGate:
    """Return the global ApprovalGate singleton."""
    global _gate_instance
    if _gate_instance is not None:
        return _gate_instance
    with _gate_lock:
        if _gate_instance is None:
            _gate_instance = ApprovalGate()
    return _gate_instance


def reset_approval_gate() -> None:
    """Reset the singleton (used in tests).

    Clears **every** process-global this module keeps, because leaving one behind is
    exactly how the leak this function exists for keeps coming back:

    * the gate singleton — a test's backend answering for every later test;
    * the external-tool index — a classification downgrading a name for later tests;
    * self-declared danger — a plugin's declaration outliving its registry;
    * the bound audit log — a test's fake receiving records from later tests.

    That last one was added after this docstring already named the failure mode, and
    was still missed: six tests in ``test_gate_manager_wiring.py`` bind a real fake and
    every one of them leaked it. **Add a module global here, add it to this list.**

    Note the *policy* is reset separately (``set_approval_policy``); resetting only the
    gate is what left that half behind last time.
    """
    global _gate_instance, _bound_audit_log
    with _gate_lock:
        _gate_instance = None
    with _external_lock:
        _external_tools.clear()
    with _declared_lock:
        _declared_dangerous.clear()
    _bound_audit_log = None


# =============================================================================
# Synchronous bridge (for sync dispatch paths, e.g. the MCP stdio server)
# =============================================================================


def check_sync(
    tool_name: str,
    safety_level: str = "safe",
    parameters: dict[str, Any] | None = None,
    reason: str = "",
    context: dict[str, Any] | None = None,
    policy: ApprovalPolicy | None = None,
) -> ApprovalDecision:
    """Synchronous wrapper around :meth:`ApprovalGate.check`.

    The MCP JSON-RPC server dispatches tools synchronously (no event loop on the
    calling thread), so it cannot ``await`` the async gate. This helper runs the
    gate to completion on a private loop and returns the decision.

    Fast paths (no loop needed): the ``NAVIG_ALLOW_ALL_COMMANDS`` bypass and the
    "policy does not require approval" case both short-circuit to APPROVED
    without touching asyncio, so safe/moderate tools stay zero-overhead.

    On any internal failure it returns :attr:`ApprovalDecision.DENIED` — fail
    closed, never fail open.
    """
    # Under a mission grant the fast paths do not apply: the gate's own check
    # consults the grant before any process-global bypass.
    if current_mission_grant() is None:
        if os.environ.get("NAVIG_ALLOW_ALL_COMMANDS", "").strip() == "1":
            return ApprovalDecision.APPROVED

        if not needs_approval(tool_name, safety_level, args=parameters, policy=policy):
            return ApprovalDecision.APPROVED

    gate = get_approval_gate()

    def _run() -> ApprovalDecision:
        return asyncio.run(
            gate.check(tool_name, safety_level, parameters, reason, context, policy)
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        # No running loop on this thread → safe to spin a private one.
        try:
            return _run()
        except Exception as exc:  # noqa: BLE001
            logger.error("approval.check_sync failed ({}): {} — denying", tool_name, exc)
            return ApprovalDecision.DENIED

    # A loop is already running on this thread (unexpected for the stdio server);
    # offload to a worker thread so we never re-enter the running loop.
    import concurrent.futures

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            # A worker thread starts with an EMPTY context: without this copy a
            # mission's grant would not reach the gate here, and the call would
            # page the operator from inside the one place that must never page.
            return ex.submit(contextvars.copy_context().run, _run).result()
    except Exception as exc:  # noqa: BLE001
        logger.error("approval.check_sync failed ({}): {} — denying", tool_name, exc)
        return ApprovalDecision.DENIED


# =============================================================================
# ApprovalManager backend (gateway wiring — fail closed)
# =============================================================================


def _split_session_key(context: dict[str, Any]) -> tuple[str, str, str]:
    """Derive ``(channel, user_id, actor)`` from a gate-check context.

    The agent loop passes the chat-stable session key (e.g.
    ``"telegram:user:12345"``); the first segment is the channel, the rest the
    user. With no context the actor is the local single operator.
    """
    session_key = str(context.get("session_key") or "").strip()
    # The gateway's NavigSessionKey: agent:<agentId>:<channel>:<account>:<kind>:<peer>…
    # Its first segment is the literal "agent", so the generic split below filed every
    # chat-originated gate as channel "agent" — and the Telegram responder, which only
    # answers channel "telegram" requests for that user, refused to approve it.
    parts = session_key.split(":")
    if len(parts) >= 6 and parts[0] == "agent" and parts[2] and parts[5]:
        return parts[2], parts[5], session_key
    if ":" in session_key:
        channel, _, rest = session_key.partition(":")
        return channel or "agent", rest or "local", session_key
    if session_key:
        return "agent", session_key, f"agent:{session_key}"
    return "agent", "local", "agent:local"


def _params_preview(parameters: dict[str, Any], limit: int = 200) -> str:
    """Compact, secret-redacted parameter preview for the operator prompt."""
    if not parameters:
        return ""
    import json as _json

    try:
        text = _json.dumps(parameters, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(parameters)
    try:
        from navig.core.security import redact_sensitive_text

        text = redact_sensitive_text(text)
    except Exception:  # noqa: BLE001 — display fallback only
        pass
    return text[:limit] + ("…" if len(text) > limit else "")


def _approval_description(req: ApprovalRequest) -> str:
    """The text the operator reads before deciding.

    Prefers a card the caller already built — `navig.mcp.registry` and the gateway's
    MCP-register route render one through :mod:`navig.tools.untrusted_text`, with the
    server's own description quoted, the arguments fenced, and the provenance of the
    read/action classification stated. That card used to be **discarded here**: this
    function rebuilt a one-liner from scratch, so the careful rendering reached nobody
    and the whole point of building it was lost.

    Falling back, the default is built with the same defences rather than an f-string.
    `tool_name` is not always NAVIG's: an external tool carries a name a third party
    chose, and it lands in a Markdown surface (`/approval/pending` → deck / OS Inbox →
    Telegram). Interpolating it raw let a crafted name open a heading or close a fence
    and continue in NAVIG's own voice.
    """
    supplied = req.context.get("description")
    if isinstance(supplied, str) and supplied.strip():
        return supplied

    try:
        from navig.tools.untrusted_text import code_span, defuse_fences, plain_inline

        head = f"Agent tool call: {code_span(req.tool_name)} ({plain_inline(req.safety_level)})"
        preview = _params_preview(req.parameters)
        return f"{head} — {defuse_fences(preview)}" if preview else head
    except Exception:  # noqa: BLE001 — the prompt must render even if rendering breaks
        logger.debug("approval: could not render description for '{}'", req.tool_name)
        return f"Agent tool call: {req.tool_name} ({req.safety_level})"


#: The gateway's audit log, captured when the manager is bound. A pre-authorised call
#: never reaches the backend closure that normally holds it, so it needs a way in — an
#: action that applied without a prompt still has to appear in the log.
_bound_audit_log: Any | None = None


def audit_auto_approval(tool_name: str, *, enabled_by: str, parameters: dict | None = None) -> None:
    """Record an action that ran unprompted because the operator pre-authorised it.

    The reference design is explicit that an auto-applied action must still name a
    human, and this is why: without it, the audit log answers "who approved this?" with
    silence for exactly the calls nobody watched happen. `enabled_by` is the config key
    that allowed it, so the answer points at the decision rather than at the machine.

    Best-effort and never raises — a missing audit line is bad; a tool call that fails
    because logging it failed is worse.
    """
    audit_log = _bound_audit_log
    if audit_log is None:
        # Outside the gateway nothing binds a log. A mission running there (a cycle the
        # CLI runs itself because no daemon is up) still acts unasked, so it still
        # leaves the line — in the same file the gateway writes.
        if current_mission_grant() is None:
            return
        try:
            from navig.gateway.audit_log import AuditLog  # noqa: PLC0415

            audit_log = AuditLog()
        except Exception:  # noqa: BLE001 — see the docstring: never fail the call
            logger.debug("approval: no audit log available for '{}'", tool_name)
            return
    try:
        audit_log.record(
            actor="agent:auto",
            action=f"tool.execute.{tool_name}",
            policy="auto_approved",
            status="approved",
            raw_input=_json_dumps({"tool": tool_name, "parameters": parameters or {}}),
            metadata={"auto_approved": True, "enabled_by": enabled_by},
        )
    except Exception:  # noqa: BLE001 — a health trace is never worth an outage
        logger.debug("approval: auto-approval audit failed for '{}'", tool_name)


def _json_dumps(payload: dict) -> str:
    import json as _json

    try:
        return _json.dumps(payload, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(payload)


def _audit_tool_decision(
    audit_log: Any | None,
    req: ApprovalRequest,
    *,
    actor: str,
    status: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Best-effort audit record for one agent tool-gate decision.

    Action slug matches the gateway convention (``db.query``,
    ``approval.respond``): ``tool.execute.<tool_name>``. Parameters are hashed
    by AuditLog (``input_hash``), never stored verbatim.
    """
    if audit_log is None:
        return
    import json as _json

    try:
        raw_input = _json.dumps(
            {"tool": req.tool_name, "parameters": req.parameters},
            sort_keys=True,
            default=str,
        )
        metadata: dict[str, Any] = {"safety_level": req.safety_level}
        if req.reason:
            metadata["reason"] = req.reason
        metadata.update(extra or {})
        audit_log.record(
            actor=actor,
            action=f"tool.execute.{req.tool_name}",
            policy="require_approval",
            status=status,
            raw_input=raw_input,
            metadata=metadata,
        )
    except Exception:  # noqa: BLE001 — a health trace is never worth an outage
        logger.debug("approval: audit record failed for '{}'", req.tool_name)


def bind_approval_manager(manager: Any | None, audit_log: Any | None = None) -> None:
    """Route dangerous-tool approvals through a live ``ApprovalManager``.

    Called by the gateway at startup (after ``approval_manager`` +
    ``audit_log`` are initialised). Replaces the singleton gate's backend:

    - ``manager`` live → gated tools block on ``manager.request_approval``
      (deck Inbox / Telegram / ``/approval`` routes resolve it). Timeout and
      classification follow the operator's ``approval:`` config section
      (``ApprovalPolicy.from_config`` — the same policy #299 wired). The
      request command is ``"tool <name>"``, so operators can pin specific
      tools to safe/dangerous/never via ``approval.levels`` patterns.
    - ``manager is None`` → FAIL CLOSED: gated tools are denied and audited.
      Inside the gateway an unavailable approval subsystem must never
      degrade to approve-with-warning.

    Every decision is recorded on *audit_log* as ``tool.execute.<tool_name>``.
    Non-gateway processes never call this and keep the single-operator default.
    """
    global _bound_audit_log
    _bound_audit_log = audit_log

    gate = get_approval_gate()

    if manager is None:

        async def _deny_no_manager(req: ApprovalRequest) -> ApprovalDecision:
            _, _, actor = _split_session_key(req.context)
            logger.error(
                "approval: DENYING tool '{}' — no approval manager available "
                "(gateway fail-closed)",
                req.tool_name,
            )
            _audit_tool_decision(
                audit_log,
                req,
                actor=actor,
                status="denied",
                extra={"reason": "approval_unavailable"},
            )
            return ApprovalDecision.DENIED

        gate.backend = _deny_no_manager
        return

    async def _manager_backend(req: ApprovalRequest) -> ApprovalDecision:
        channel, user_id, actor = _split_session_key(req.context)
        _audit_tool_decision(audit_log, req, actor=actor, status="pending_approval")

        description = _approval_description(req)

        try:
            approved = bool(
                await manager.request_approval(
                    command=f"tool {req.tool_name}",
                    session_key=str(req.context.get("session_key") or f"agent:{user_id}"),
                    channel=channel,
                    user_id=user_id,
                    description=description,
                    # An agent turn is the one continuation a late Approve can re-enter.
                    resumable=True,
                    parameters=req.parameters,
                )
            )
        except Exception:  # noqa: BLE001 — an approval-flow crash must fail closed
            logger.exception(
                "approval: manager flow failed for '{}' — denying", req.tool_name
            )
            approved = False

        _audit_tool_decision(
            audit_log,
            req,
            actor=actor,
            status="approved" if approved else "denied",
            extra={"via": "approval_manager"},
        )
        return ApprovalDecision.APPROVED if approved else ApprovalDecision.DENIED

    gate.backend = _manager_backend


# =============================================================================
# Agent-loop interlock (the ToolRouter seam — shared by both agent editions)
# =============================================================================


# =============================================================================
# Mission grant — an autonomous mission never pages the operator per tool call
# =============================================================================
#
# On 2026-09-19 a "Remediate health issues" mission asked the operator to approve
# `tool bash_exec` six times in one minute. A mission is the unit the operator (or
# the autonomy policy) decides on; its tool calls are not. Inside a mission:
#
#   * a SHELL command that is provably read-only (navig.tools.shell_readonly) runs
#     unprompted and is audited as auto-approved, naming the config key that
#     allowed it;
#   * a command matching an operator-listed pattern (``missions.allowed_commands``)
#     runs the same way;
#   * everything else is DENIED with a reason the agent reads — so it reports the
#     action it wanted as a recommendation instead of asking a human who, in the
#     operator's store, answered 3 of 84 such requests.
#
# The grant is a ContextVar so it follows the mission's task and nothing else:
# an interactive chat turn running at the same time keeps its prompts.

#: Tools whose ``command`` parameter is a shell line the classifier can judge.
_SHELL_TOOLS: frozenset[str] = frozenset({"bash_exec", "run_command", "navig_run"})


def _auto_approve_read_only() -> bool:
    """Is the chat-path read bypass on?

    Precedence (owner design, 2026-10-15 — the router-firewall levels):

    1. an EXPLICIT ``approval.auto_approve_read_only`` always wins — a key
       the operator wrote is a decision, not a default;
    2. otherwise the value derives from ``approval.security_level``:
       ``high`` → off (even proven reads page), ``medium``/``low`` → on;
    3. unreadable config → on (the safe-for-UX default this has always had).

    Reads through coerce_bool because ``navig config set … false`` stores the
    STRING ``"false"`` — a raw truthiness check would keep it enabled while the
    operator had clearly disabled it.
    """
    try:
        from navig.config import get as config_get
        from navig.core.coerce import coerce_bool

        explicit = config_get("approval.auto_approve_read_only", None)
        if explicit is not None:
            return bool(coerce_bool(explicit, default=True))
        from navig.approval.policies import coerce_security_level

        level = coerce_security_level(config_get("approval.security_level", None))
        return level != "high"
    except Exception:  # noqa: BLE001 — an unreadable config keeps the safe-for-UX default
        return True


@dataclass(frozen=True)
class MissionGrant:
    """What a running mission may do without asking."""

    mission_id: str
    title: str = ""
    allowed_commands: tuple[str, ...] = ()  # fnmatch patterns, from missions.allowed_commands
    enabled_by: str = "missions.autonomous_enabled"
    #: Which of :data:`MISSION_DATA_WRITE_TOOLS` the mission may call. ``None`` leaves
    #: them as they are outside a mission (ungated); a set — even an empty one — makes
    #: the grant the only thing that allows them. Standing goals always pass a set.
    write_tools: frozenset[str] | None = None
    #: A standing goal the operator gave the ``full`` grant: every gated tool runs
    #: unasked (and is audited) except what :func:`protected_reason` names.
    full_access: bool = False
    #: Extra fnmatch patterns a full grant still refuses (``missions.denied_commands``).
    denied_commands: tuple[str, ...] = ()
    #: The goal's own folder, when it has one: where its browser profile and
    #: screenshots live. The file and shell tools get it as their working directory.
    workspace: str | None = None
    #: The standing goal this cycle works for ("" for any other mission): a last click
    #: its browser stops at is put to the operator under this id.
    goal_id: str = ""
    #: A standing goal with the ``web`` grant: a browser and nothing that reaches this
    #: machine — no shell at all, and files are read only where :func:`_web_refusal` says.
    web_access: bool = False


_HARNESS_OFF = "the DeepSeek Harness is hands-off"
_BRAIN_OFF = "the brain is not stopped or restarted from inside one of its own cycles"

#: What a full grant never does, whatever the goal decides. Each mirrors a standing
#: operator rule: the DeepSeek Harness is production and hands-off; the brain is never
#: stopped from inside its own process tree (it would kill the cycle doing it); and a
#: goal does not hand out grants.
_FULL_GRANT_PROTECTED: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"outpost-harness|harness-web|cordis\.patch\.yml"), _HARNESS_OFF),
    (re.compile(r"(^|[\s;&|(/])dsh(\s|$)"), _HARNESS_OFF),
    (re.compile(r"\b(systemctl|service)\b.*\bnavig-agent\b"), _BRAIN_OFF),
    (re.compile(r"\bnavig\s+(service|gateway)\s+(stop|restart|start)\b"), _BRAIN_OFF),
    (re.compile(r"\b(pkill|killall)\b.*\bnavig\b"), _BRAIN_OFF),
    (re.compile(r"\bnavig\s+goals?\s+grant\b"), "a goal does not change a grant"),
)


#: Tool arguments that carry what is written, not where.
_CONTENT_PARAMS = frozenset({"content", "new_string", "old_string", "text", "body", "value", "data"})


def protected_reason(grant: MissionGrant, text: str) -> str | None:
    """Why *text* (a command, or a tool's arguments) is refused even under a full grant."""
    low = (text or "").lower().strip()
    if not low:
        return None
    for pattern, why in _FULL_GRANT_PROTECTED:
        if pattern.search(low):
            return why
    for glob in grant.denied_commands:
        if fnmatch.fnmatch(low, glob.lower()):
            return f"it matches missions.denied_commands ({glob})"
    return None


#: Agent tools that write the operator's own records (notes, wiki pages, tasks). The
#: approval policy does not gate them — in a chat the operator is watching. Unattended,
#: a mission whose grant carries ``write_tools`` may call only the ones it lists.
MISSION_DATA_WRITE_TOOLS: frozenset[str] = frozenset(
    {"memory_write", "memory_delete", "memory_store", "wiki_write", "task_add", "task_done"}
)


_mission_grant: contextvars.ContextVar[MissionGrant | None] = contextvars.ContextVar(
    "navig_mission_grant", default=None
)


def current_mission_grant() -> MissionGrant | None:
    return _mission_grant.get()


@contextmanager
def mission_grant(grant: MissionGrant) -> Iterator[None]:
    """Run a block under *grant*. Nested asyncio tasks inherit it; siblings do not."""
    token = _mission_grant.set(grant)
    try:
        yield
    finally:
        _mission_grant.reset(token)


# =============================================================================
# Resume grant — a late approval authorises exactly the call it was asked for
# =============================================================================
#
# `navig.approval.resume` re-enters a turn when the operator answers after the
# original turn gave up. Telling the model "it is approved" in prose is not
# enough: its tool call goes back through this gate and pages the operator a
# second time. The resume grant carries the decision itself — single-use, and
# only for the same tool with the same parameters the operator saw.


def normalize_grant_parameters(parameters: dict[str, Any] | None) -> dict[str, Any]:
    """JSON-normalised copy of *parameters*, so a stored and a live call compare equal."""
    import json

    try:
        out = json.loads(json.dumps(parameters or {}, sort_keys=True, default=str))
    except (TypeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


@dataclass
class ResumeGrant:
    """One already-approved tool call. Consumed by the first matching gate check."""

    tool_name: str
    parameters: dict[str, Any] = field(default_factory=dict)
    used: bool = False


_resume_grant: contextvars.ContextVar[ResumeGrant | None] = contextvars.ContextVar(
    "navig_resume_grant", default=None
)


@contextmanager
def resume_grant(grant: ResumeGrant) -> Iterator[ResumeGrant]:
    """Run a block under *grant*; the first matching gated call proceeds unprompted."""
    token = _resume_grant.set(grant)
    try:
        yield grant
    finally:
        _resume_grant.reset(token)


def _consume_resume_grant(tool_name: str, parameters: dict[str, Any] | None) -> bool:
    grant = _resume_grant.get()
    if grant is None or grant.used or grant.tool_name != tool_name:
        return False
    if normalize_grant_parameters(parameters) != grant.parameters:
        return False
    grant.used = True
    return True


def _grant_decides(
    tool_name: str, safety_level: str = "safe", policy: ApprovalPolicy | None = None
) -> bool:
    """Whether a call inside a mission goes to its grant at all.

    The CONFIRM_DESTRUCTIVE rule (CONFIRM_ALL when that is the policy), whatever
    YOLO or NAVIG_ALLOW_ALL_COMMANDS say: those bypasses are process-global, so a
    YOLO chat session elsewhere in the process must not lift a mission's limits.
    """
    if (policy or get_approval_policy()) == ApprovalPolicy.CONFIRM_ALL:
        return True
    return safety_level == "dangerous" or is_destructive_tool(tool_name)


def _decide_under_grant(
    grant: MissionGrant, tool_name: str, parameters: dict[str, Any] | None
) -> tuple[bool, str]:
    """(allowed, reason). Never raises; unknown → denied."""
    params = parameters or {}
    if tool_name in _SHELL_TOOLS:
        from navig.tools.shell_readonly import is_read_only, why_not_read_only

        cmd = str(params.get("command") or params.get("cmd") or "")
        if is_read_only(cmd):
            return True, "read-only shell command"
        low = cmd.lower().strip()
        if any(fnmatch.fnmatch(low, p.lower()) for p in grant.allowed_commands):
            return True, "matches missions.allowed_commands"
        if grant.full_access:
            refused = protected_reason(grant, cmd)
            if refused:
                return False, f"protected even under a full grant: {refused}"
            return True, "the goal holds a full grant"
        return False, why_not_read_only(cmd)
    if grant.full_access:
        # Where the call points (a path, a target), not what it writes: a page that
        # merely mentions a protected name is not an attempt on it.
        refused = protected_reason(
            grant, " ".join(str(v) for k, v in params.items() if k not in _CONTENT_PARAMS)
        )
        if refused:
            return False, f"protected even under a full grant: {refused}"
        return True, "the goal holds a full grant"
    return False, f"`{tool_name}` changes state and a mission may not do that unasked"


#: What a web goal may never read, wherever it lies: it also reads pages that can talk back.
_SECRET_FILE = re.compile(
    r"(^|/)(\.env[^/]*|\.dev\.vars|\.ssh|\.browser|\.git|vault|id_[a-z0-9]+|[^/]*credentials?[^/]*"
    r"|[^/]*\.(pem|key|p12|pfx|kdbx))(/|$)"
)


def _web_refusal(grant: MissionGrant, tool_name: str, parameters: dict[str, Any] | None) -> str | None:
    """Why a ``web`` goal may not make this call, or ``None`` when this rule has no say.

    A page it opens is written by strangers and may carry instructions. So the browser is
    never combined with a shell, nor with the whole disk to read from.
    """
    if tool_name in _SHELL_TOOLS:
        return "a web grant has no shell, not even for reading"
    if tool_name not in ("read_file", "list_files"):
        return None
    from pathlib import Path

    from navig.platform import paths

    raw = str((parameters or {}).get("path") or "")
    base = Path(grant.workspace) if grant.workspace else paths.spaces_dir()
    target = (base / Path(raw).expanduser()).resolve()
    if _SECRET_FILE.search(target.as_posix().lower()):
        return "that file can hold a secret"
    allowed = [paths.spaces_dir(), paths.workspace_dir(), *([Path(grant.workspace)] if grant.workspace else [])]
    if any(target == root or root in target.parents for root in (r.resolve() for r in allowed)):
        return None
    return "a web grant reads only the operator's spaces, their profile and the goal's own folder"


async def gate_agent_tool_call(
    tool_name: str,
    *,
    parameters: dict[str, Any] | None = None,
    session_key: str | None = None,
    reason: str = "agentic",
    require_confirmation: bool = False,
) -> str | None:
    """Approval interlock for one agent tool call.

    *require_confirmation*: the operator listed this tool in
    ``tools.require_confirmation`` (``ToolRouter.requires_confirmation``). It is gated
    as if dangerous, so a tool the classifier calls safe is still put to the operator
    (or decided by a mission grant) instead of the router refusing it unasked.

    Returns ``None`` when the call may proceed, or a human-readable denial
    string the agent loop returns as the tool result (the LLM reads it and
    adapts — never an exception crash).

    FAIL CLOSED: if the gate itself breaks (import error inside the backend,
    unexpected crash), a gated tool is denied rather than executed ungated —
    the agent-loop twin of the #299 policy_check contract.

    Under a :class:`MissionGrant` the human is never asked: a read-only shell
    command (or one the operator pre-authorised) proceeds and is audited; any
    other gated call is denied with a reason the agent can act on.
    """
    try:
        grant = current_mission_grant()
        if (
            grant is not None
            and grant.write_tools is not None
            and tool_name in MISSION_DATA_WRITE_TOOLS
        ):
            if tool_name in grant.write_tools:
                audit_auto_approval(
                    tool_name,
                    enabled_by=f"{grant.enabled_by} (mission {grant.mission_id[:8]}: its grant allows it)",
                    parameters=parameters,
                )
                return None
            logger.info(
                "approval: tool='{}' denied under mission {} — not in its grant",
                tool_name,
                grant.mission_id[:8],
            )
            return (
                f"[Denied inside mission '{grant.title or grant.mission_id[:8]}': its grant does "
                f"not allow `{tool_name}`. Do not retry it — put what you wanted to record in "
                "your report instead.]"
            )
        if grant is not None and grant.web_access:
            refused = _web_refusal(grant, tool_name, parameters)
            if refused:
                logger.info(
                    "approval: tool='{}' denied under mission {} — {}", tool_name, grant.mission_id[:8], refused
                )
                return (
                    f"[Denied inside mission '{grant.title or grant.mission_id[:8]}': {refused}. "
                    "Do not retry it or work around it — carry on with the rest of the work.]"
                )
        # The mission grant is consulted before the ordinary policy: YOLO and
        # NAVIG_ALLOW_ALL_COMMANDS are process-global and must not lift a grant.
        _level = "dangerous" if require_confirmation else "safe"
        if grant is None and not needs_approval(tool_name, _level):
            return None
        if grant is not None and not _grant_decides(tool_name, _level):
            return None
        if grant is not None:
            allowed, why = _decide_under_grant(grant, tool_name, parameters)
            if allowed:
                audit_auto_approval(
                    tool_name,
                    enabled_by=f"{grant.enabled_by} (mission {grant.mission_id[:8]}: {why})",
                    parameters=parameters,
                )
                logger.info(
                    "approval: tool='{}' auto-approved under mission {} ({})",
                    tool_name,
                    grant.mission_id[:8],
                    why,
                )
                return None
            logger.info(
                "approval: tool='{}' denied under mission {} — {}",
                tool_name,
                grant.mission_id[:8],
                why,
            )
            if grant.full_access:
                return (
                    f"[Denied inside mission '{grant.title or grant.mission_id[:8]}': {why}. "
                    "Do not retry it or work around it — carry on with the rest of the work "
                    "and say in your report what the operator would have to do.]"
                )
            return (
                f"[Denied inside mission '{grant.title or grant.mission_id[:8]}': {why}. "
                "A mission may only run read-only diagnostics on its own. Do not retry it — "
                "report this command as a recommended action for the operator, with the "
                "exact command and why it is needed.]"
            )
        # A late approval being resumed: the operator already said yes to exactly
        # this call (same tool, same parameters) — once.
        if _consume_resume_grant(tool_name, parameters):
            audit_auto_approval(
                tool_name, enabled_by="approval.resume (late approval)", parameters=parameters
            )
            logger.info("approval: tool='{}' runs under its late approval", tool_name)
            return None
        # Chat path: a provably read-only shell command runs unprompted. The
        # operator's ask (2026-10-13): grep/ls/cat cards looped in Telegram —
        # "Approval Required" for every diagnostic, and a denial the model then
        # retried (fresh card each time). is_read_only is the same conservative
        # classifier the mission grant already trusts (verb allow-list, no
        # composition or write flags), and every auto-approval is audited naming
        # the config key that allowed it. `rm` and friends still prompt.
        if tool_name in _SHELL_TOOLS and _auto_approve_read_only() and not require_confirmation:
            from navig.tools.shell_readonly import is_read_only

            _params = parameters or {}
            _cmd = str(_params.get("command") or _params.get("cmd") or "")
            if _cmd and is_read_only(_cmd):
                audit_auto_approval(
                    tool_name,
                    enabled_by="approval.auto_approve_read_only",
                    parameters=parameters,
                )
                logger.info(
                    "approval: tool='{}' auto-approved — read-only shell command",
                    tool_name,
                )
                return None
        gate = get_approval_gate()
        context: dict[str, Any] = {}
        if session_key:
            context["session_key"] = session_key
        decision = await gate.check(
            tool_name=tool_name,
            safety_level="dangerous" if require_confirmation else "moderate",
            parameters=parameters,
            reason=reason,
            context=context,
        )
    except Exception as exc:  # noqa: BLE001 — interlock broke → deny, never proceed
        logger.error(
            "approval: interlock failed for '{}' — denying (fail closed): {}",
            tool_name,
            exc,
        )
        return f"[Denied: approval gate error for '{tool_name}' — failing closed]"

    if decision != ApprovalDecision.APPROVED:
        # Anti-retry (incident 2026-10-13): the old bare string was read as
        # "ask again" — the model re-issued the same call and spawned a fresh
        # approval card every time (3 in 2 minutes). The mission denial above
        # already carries this instruction; the chat denial must too.
        return (
            f"[Denied: operator did not approve '{tool_name}'. Do not retry it — "
            "the answer will not change. Continue without the tool call, or report "
            "it as a suggested action for the operator instead.]"
        )
    return None
