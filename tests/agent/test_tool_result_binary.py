"""A tool result's binary payload never reaches the model as text.

The browser tool attaches the page's screenshot to its result as ``bytes``. Serialising
that for the LLM fell back to ``str(dict)``: a 10 KB JPEG became ~30,000 characters of
byte escapes in the conversation, carried on every later turn. Measured on a live
standing-goal cycle (2026-12-12): the prompt went from 24,065 to 54,204 characters across
one browser step.
"""

from __future__ import annotations

import json

from navig.agent.agent_tool_registry import _result_to_str, _without_binary
from navig.tools.registry import ToolResult

JPEG = bytes(range(256)) * 40  # 10,240 bytes, every byte value: the worst case for repr()


def test_a_screenshot_in_a_result_costs_a_line_not_the_picture():
    result = ToolResult(
        name="browser_tool", success=True,
        output={"result": "navigated → https://example.com", "url": "https://example.com", "_screenshot": JPEG},
    )

    text = _result_to_str(result)

    assert len(text) < 300, f"{len(text)} characters for a result whose text is one line"
    data = json.loads(text)
    assert data["result"] == "navigated → https://example.com" and data["url"] == "https://example.com"
    assert data["_screenshot"] == "<10240 bytes of binary data, not shown>"
    assert chr(92) + "x" not in text, "no byte escapes"


def test_binary_is_noted_wherever_it_sits_and_nothing_else_changes():
    nested = {"a": [1, "two", {"blob": bytearray(b"abc")}], "b": (memoryview(b"xy"), None), "c": "text"}

    assert _without_binary(nested) == {
        "a": [1, "two", {"blob": "<3 bytes of binary data, not shown>"}],
        "b": ["<2 bytes of binary data, not shown>", None],
        "c": "text",
    }
    plain = {"stdout": "ok", "returncode": 0, "items": [1, 2]}
    assert json.loads(_result_to_str(ToolResult(name="t", success=True, output=plain))) == plain
    assert _result_to_str(ToolResult(name="t", success=True, output="as is")) == "as is"
    assert _result_to_str(ToolResult(name="t", success=True, output=b"raw")) == "<3 bytes of binary data, not shown>"
    assert _result_to_str(ToolResult(name="t", success=False, error="boom")) == "[ERROR] boom"
