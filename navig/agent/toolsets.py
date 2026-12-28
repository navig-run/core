"""
navig.agent.toolsets — Named toolset definitions for the agentic ReAct loop.

Toolsets scope which tools the LLM can see in each `tools=[]` parameter.
Narrower toolsets = cheaper schemas + better tool selection + lower latency.

Usage:
    from navig.agent.toolsets import TOOLSETS, resolve_toolset_names, validate_toolset
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# Toolset Definitions
# ─────────────────────────────────────────────────────────────

#: Core read/write/execute tools available in every agentic session.
NAVIG_CORE_TOOLS: frozenset[str] = frozenset({"bash_exec", "read_file", "write_file", "list_files"})

#: Complete toolset registry. ``None`` means "all registered tools".
TOOLSETS: dict[str, list[str] | None] = {
    # Minimal safe surface for general tasks
    "core": list(NAVIG_CORE_TOOLS),
    # Look at files, change none (a standing goal that works on websites)
    "files_read": ["read_file", "list_files"],
    # Web retrieval only
    "search": ["search", "web_fetch", "domain_lookup"],
    # Core + search combined (good for research tasks)
    "research": [
        "bash_exec",
        "read_file",
        "write_file",
        "list_files",
        "file_search",
        "grep_search",
        "search",
        "web_fetch",
        "domain_lookup",
        "wiki_search",
        "wiki_read",
        "kb_lookup",
        "memory_read",
        "search_all",
    ],
    # Software development tasks
    "code": [
        "bash_exec",
        "read_file",
        "write_file",
        "list_files",
        "edit_file",
        "file_search",
        "grep_search",
        "search",
        "web_fetch",
        "domain_lookup",
    ],
    # Git operations (status, diff, log, commit, stash)
    "git": ["git_status", "git_diff", "git_log", "git_commit", "git_stash"],
    # Structured DevOps command surface (requires owner_only clearance)
    "devops": [
        "bash_exec",
        "read_file",
        "write_file",
        "list_files",
        "navig_run",
        "navig_file_add",
        "navig_file_get",
        "navig_file_show",
        "navig_db_query",
        "navig_db_dump",
        "navig_db_list",
        "navig_docker_ps",
        "navig_docker_logs",
        "navig_docker_exec",
        "navig_docker_restart",
        "navig_host_show",
        "navig_host_test",
        "navig_host_monitor",
        "navig_web_vhosts",
        "navig_web_reload",
        "navig_app_list",
        "navig_app_show",
        "git_status",
        "git_diff",
        "git_log",
        # NOT git_stash: this list only became live when the registry started
        # honouring it (2026-10-16), and the stash is one stack shared by every
        # worktree and session — a mutating tool must be asked for via "git".
    ],
    # In-loop planning (offered only to sessions with a live plan — see
    # plan_tools.apply_plan_toolsets). The tools register unconditionally.
    "plan": ["plan_add_step", "plan_show", "plan_approve"],
    # Structured operator questions (ask_user). Always requested as a tag so a
    # gateway turn offers it; its check_fn hides it where no question channel
    # is bound (CLI/one-shot), keeping those schemas unchanged.
    "questions": ["ask_user"],
    # Read-only runtime inspection — never on by default; reachable via `full`
    # (or an explicit request for this tag) so discovery costs no schema by default.
    "introspection": ["plugin_inspect", "module_list"],
    # Knowledge base + wiki access.
    # NB: `fts_search` used to be listed here and is NOT an agent tool — it is a
    # method on `navig.memory.conversation`'s store. A name the registry cannot
    # dispatch does not reach the model at all, so this toolset silently offered
    # four tools while claiming five. Exposing conversation full-text search as a
    # real tool is worth doing; it is a feature, not a table entry.
    "memory": ["memory_read", "memory_write", "memory_delete", "kb_lookup"],
    # One search across the user's own sources (connectors, wiki, Cabinet, past chats)
    "search_all": ["search_all"],
    # Wiki-specific toolset
    "wiki": ["wiki_search", "wiki_read", "wiki_write"],
    # The user's saved prompt library (read-only): "which prompt should I use for X?"
    "prompts": ["prompt_library_search", "prompt_library_get"],
    # Remote agent executor (multi-host, file read, host switch)
    "remote": [
        "remote_execute",
        "remote_file_read",
        "remote_host_switch",
        "remote_multi_host",
    ],
    # LSP integration (diagnostics, navigation, symbols)
    "lsp": ["lsp_diagnostics", "lsp_definition", "lsp_references", "lsp_symbols"],
    # Sub-agent delegation. ⚠ NOT WIRED: `delegate.py` defines the tool but
    # `register_delegate_tool()` has no caller and `register_all_tools()` does not
    # include it, so selecting this toolset yields an agent with ZERO tools. The
    # live multi-agent path is `coordinator` (which caps recursion by stripping
    # "delegation"/"full"/"coordinator" from its children). Kept as the recorded
    # design; `tests/agent/test_toolset_registry_parity.py` pins the empty state so
    # wiring it flips a test rather than going unnoticed.
    "delegation": ["delegate_task"],
    # Headless browser automation — one batchable CLI-like tool (navigate/snapshot/
    # click @eN/fill/screenshot/…). Backed by Playwright; per-chat persistent session.
    "browser": ["browser_tool"],
    # All registered tools (use sparingly — large schema)
    "full": None,
}

# ─────────────────────────────────────────────────────────────
# Parallel-safety classifications
# ─────────────────────────────────────────────────────────────

#: Tools that are safe to execute concurrently within a single turn.
PARALLEL_SAFE_TOOLS: frozenset[str] = frozenset(
    {
        "search",
        "web_fetch",
        "domain_lookup",
        "read_file",
        "list_files",
        "file_search",
        "grep_search",
        "plugin_inspect",
        "module_list",
        "wiki_search",
        "search_all",
        "wiki_read",
        "kb_lookup",
        "memory_read",
        "fts_search",
        "prompt_library_search",
        "prompt_library_get",
        "navig_db_list",
        "navig_host_show",
        "navig_host_test",
        "navig_host_monitor",
        "navig_docker_ps",
        "navig_docker_logs",
        "navig_file_show",
        "navig_file_get",
        "navig_web_vhosts",
        "navig_app_list",
        "navig_app_show",
        "git_status",
        "git_diff",
        "git_log",
        "git_stash",
        # Remote executor (read-only / stateless)
        "remote_execute",
        "remote_file_read",
        "remote_host_switch",
        # Plan / task observability
        "get_plan_context",
        "todo_show",
        "background_task_status",
        "background_task_output",
        # Worktree / coordinator reads
        "worktree_list",
        "coordinator_status",
        # LSP read-only queries
        "lsp_diagnostics",
        "lsp_definition",
        "lsp_references",
        "lsp_symbols",
    }
)

#: Tools that MUST run sequentially — any mutation or stateful side effect.
NEVER_PARALLEL_TOOLS: frozenset[str] = frozenset(
    {
        "bash_exec",
        "write_file",
        "edit_file",
        # Blocks a whole human turn while waiting for the operator's answer.
        "ask_user",
        "memory_write",
        "memory_delete",
        "wiki_write",
        "navig_run",
        "navig_file_add",
        "navig_db_query",
        "navig_db_dump",
        "navig_docker_exec",
        "navig_docker_restart",
        "navig_web_reload",
        "delegate_task",
        "git_commit",
        "remote_multi_host",
        # Stateful shared page — batched calls mutate one browser session.
        "browser_tool",
    }
)


# ─────────────────────────────────────────────────────────────
# Public helpers
# ─────────────────────────────────────────────────────────────


def validate_toolset(name: str) -> None:
    """Raise ``ValueError`` if *name* is not a known toolset.

    Args:
        name: Toolset name to validate.

    Raises:
        ValueError: If the toolset name is not registered.
    """
    if name not in TOOLSETS:
        known = ", ".join(sorted(TOOLSETS))
        raise ValueError(f"Unknown toolset {name!r}. Valid options: {known}")


def resolve_toolset_names(name: str) -> list[str] | None:
    """Return the list of tool names for a given toolset.

    Args:
        name: Toolset name (must be in :data:`TOOLSETS`).

    Returns:
        List of tool names, or ``None`` if the toolset is ``"full"``
        (meaning all registered tools should be used).

    Raises:
        ValueError: If the toolset name is unknown.
    """
    validate_toolset(name)
    return TOOLSETS[name]


def merge_toolsets(toolsets: list[str]) -> list[str] | None:
    """Merge multiple toolset names into a deduplicated tool list.

    Returns ``None`` if any toolset resolves to ``"full"`` (all tools).

    Args:
        toolsets: List of toolset names to merge.

    Returns:
        Deduplicated tool list in stable order, or ``None`` for "all tools".
    """
    seen: dict[str, None] = {}  # use dict to maintain insertion order
    for ts_name in toolsets:
        names = resolve_toolset_names(ts_name)
        if names is None:
            return None  # "full" trumps everything
        for n in names:
            seen[n] = None
    return list(seen)


def is_parallel_safe(tool_name: str) -> bool:
    """Return True if *tool_name* is safe to run concurrently."""
    if tool_name in NEVER_PARALLEL_TOOLS:
        return False
    return tool_name in PARALLEL_SAFE_TOOLS
