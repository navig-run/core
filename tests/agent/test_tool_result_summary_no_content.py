"""The /trace debug summary of a tool result carries its shape, never its content.

``result_summary`` is rendered under a Telegram reply when ``/trace debug on`` is set.
It used to be the first 120 characters of the result, so a ``read_file`` on a ``.env``
put the secret in the chat even when the model left it out of its answer.
"""

from __future__ import annotations

from navig.agent.conv.agent import _summarize_tool_result


def test_a_secret_in_a_tool_result_never_reaches_the_summary() -> None:
    secret = "sk-abc123SECRETVALUE"
    summary = _summarize_tool_result(f"OPENAI_API_KEY={secret}\nDB_PASSWORD=hunter2\n")
    assert secret not in summary
    assert "hunter2" not in summary
    assert "OPENAI_API_KEY" not in summary


def test_the_summary_reports_the_size() -> None:
    assert _summarize_tool_result("one\ntwo") == "7 chars · 2 lines"
    assert _summarize_tool_result("x") == "1 chars · 1 line"
    assert _summarize_tool_result("") == "0 chars · 0 lines"
