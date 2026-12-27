"""Listing tools while another one registers must not crash the turn that is reading.

Seen in the landing gate on 2026-12-25: a background registration landed inside
``available_names()`` → "dictionary changed size during iteration".
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.agent.agent_tool_registry import AgentToolEntry, AgentToolRegistry


@pytest.mark.parametrize("read", ["available_names", "capability_summary", "get_openai_schemas"])
def test_a_tool_registered_mid_read_does_not_break_the_read(read):
    registry = AgentToolRegistry()

    def entry(name, check_fn=None):
        tool = SimpleNamespace(name=name, description=name, parameters=[], owner_only=False)
        schema = {"type": "function", "function": {"name": name, "parameters": {}}}
        return AgentToolEntry(name=name, schema=schema, tool_ref=tool, toolset="core", check_fn=check_fn)

    late = iter(range(100))

    def registers_another() -> bool:
        # Straight into the store: the moment another thread's register() lands.
        name = f"late_{next(late)}"
        registry._entries[name] = entry(name)
        return True

    registry._entries["first"] = entry("first", registers_another)
    registry._entries["second"] = entry("second", registers_another)

    getattr(registry, read)()

    assert {"first", "second"} <= set(registry.available_names())
