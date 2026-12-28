"""Every advertised tool schema must be JSON Schema a provider accepts.

One malformed tool makes the provider reject the WHOLE request, so a goal that merely
had ``calendar_update`` on offer could not run at all: Claude, Groq and OpenAI each
answered 400, and the tool-less fallback model returned nothing.
"""

from __future__ import annotations

from typing import Any

from navig.agent.agent_tool_registry import _AGENT_REGISTRY, _build_openai_schema
from navig.agent.tools import register_all_tools
from navig.agent.tools.calendar_tools import CalendarUpdateTool, register_calendar_tools

_TYPES = {"string", "number", "integer", "boolean", "array", "object", "null"}


def _problems(schema: Any, path: str) -> list[str]:
    if not isinstance(schema, dict):
        return [f"{path}: not an object"]
    found: list[str] = []
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        found.append(f"{path}: required must be a list of names, got {required!r}")
    declared = schema.get("type")
    types = declared if isinstance(declared, list) else [declared] if declared else []
    found += [f"{path}: unknown type {t!r}" for t in types if t not in _TYPES]
    if "array" in types and "items" not in schema:
        found.append(f"{path}: array without items")
    for name, child in (schema.get("properties") or {}).items():
        found += _problems(child, f"{path}.{name}")
    if "items" in schema:
        found += _problems(schema["items"], f"{path}[]")
    return found


def test_every_registered_tool_has_a_schema_providers_accept() -> None:
    register_all_tools()
    register_calendar_tools()
    entries = _AGENT_REGISTRY._entries
    assert "calendar_update" in entries
    assert len(entries) >= 40, "the scan lost its subjects"

    problems = [p for name, e in entries.items() for p in _problems(e.schema["parameters"], name)]

    assert problems == []


def test_a_per_parameter_required_flag_moves_to_the_object() -> None:
    tool = CalendarUpdateTool()

    parameters = _build_openai_schema(tool, [])["parameters"]

    assert parameters["required"] == ["ref", "action"]
    assert "required" not in parameters["properties"]["ref"]
    assert tool.parameters["ref"]["required"] is True, "the tool's own declaration is left alone"
