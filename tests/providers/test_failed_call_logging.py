"""A failed AI call is logged by its shape: the conversation never reaches a log file.

Until 2026-12-28 every non-200 answer wrote the first 600 characters of the request (the
system prompt, then whatever the operator said) into gateway.log.
"""

from __future__ import annotations

import json

import httpx
import pytest

from navig.providers import clients
from navig.providers.clients import describe_request_body

pytestmark = pytest.mark.unit

PRIVATE = "my doctor said the results are bad"
BODY = {
    "model": "grok-4",
    "messages": [{"role": "system", "content": "You are X"}, {"role": "user", "content": PRIVATE}],
    "temperature": 0.7,
    "stream": False,
    "tools": [{"type": "function", "function": {"name": "t", "description": PRIVATE}}],
    "stop": [PRIVATE],
}


def test_the_description_keeps_the_structure_and_drops_the_text():
    text = describe_request_body(BODY)
    assert PRIVATE not in text and "You are X" not in text
    for part in ("model=grok-4", "system:9", f"user:{len(PRIVATE)}", "tools=1", "also=stop"):
        assert part in text


def test_a_long_conversation_stays_one_short_line():
    text = describe_request_body({"model": "m", "messages": [{"role": "user", "content": "x"}] * 200})
    assert "192 earlier" in text and len(text) < 200


def test_the_direct_call_logs_the_shape(monkeypatch):
    from navig.llm import generate

    seen: list[str] = []
    monkeypatch.setattr(generate.logger, "warning", lambda msg, *a: seen.append(msg % a))
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, **_: httpx.Response(403, json={"error": "no"}, request=httpx.Request("POST", url)),
    )
    monkeypatch.setattr(generate, "_resolve_dispatch_credential", lambda _p: ("k", None))
    with pytest.raises(httpx.HTTPStatusError):
        generate._call_direct_openai_compat(messages=BODY["messages"], provider="xai", model="grok-4", temperature=0.7, max_tokens=5,
            timeout=1.0, base_url=None)
    logged = "\n".join(seen)
    assert "Direct call to" in logged and PRIVATE not in logged


def _client(name="xai"):
    client = clients.OpenAIClient.__new__(clients.OpenAIClient)
    client.config = type("C", (), {"name": name})()
    return client


def test_an_error_given_as_a_plain_sentence_is_read():
    """xAI answers {"code": …, "error": "<sentence>"}; the raw JSON used to be the message."""
    body = json.dumps({"code": "permission-denied", "error": "Your team has used all available credits"})
    err = clients.OpenAIClient._parse_error(_client(), 403, body)
    assert err.message == "Your team has used all available credits"
    assert err.error_type == "billing"  # → the long cooldown, not a retry every minute


def test_a_plain_refusal_is_not_a_billing_problem():
    err = clients.OpenAIClient._parse_error(_client(), 403, json.dumps({"code": "denied", "error": "No access"}))
    assert (err.message, err.error_type) == ("No access", "denied")


# Log lines at INFO and above that may quote text, each for a stated reason.
_ALLOWED = {  # file → how many such lines
    "agent/plan_execute.py": 1,  # the model's malformed plan, needed to see why it did not parse
    "approval/resume.py": 1,  # the only copy left of a result that could not be delivered
    "comms/matrix_webhook.py": 1,  # the server's error answer
    "gateway/channels/telegram.py": 1,  # a stranger refused at the door
    "hooks/executor.py": 2,  # a hook's stderr
    "integrations/comms_router.py": 1,  # the SMS provider's error answer
    "permissions/loader.py": 1,  # the denied call is the audit record
}
_SPOKEN = ("text", "message", "prompt", "content", "body", "question", "transcript", "payload")


def test_no_new_log_line_quotes_what_people_say():
    import ast
    from collections import Counter
    from pathlib import Path

    import navig

    root = Path(navig.__file__).parent
    found: Counter[str] = Counter()
    scanned = 0
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "logger." not in source:
            continue
        scanned += 1
        for node in ast.walk(ast.parse(source)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in {"info", "warning", "error"} or ast.unparse(node.func.value) != "logger":
                continue
            for arg in node.args[1:]:
                sliced = [s for s in ast.walk(arg) if isinstance(s, ast.Subscript) and isinstance(s.slice, ast.Slice)]
                if any(word in ast.unparse(s.value).lower() for s in sliced for word in _SPOKEN):
                    found[path.relative_to(root).as_posix()] += 1
    assert scanned > 300, "the scan did not see the source tree"
    extra = {name: n for name, n in found.items() if n > _ALLOWED.get(name, 0)}
    assert not extra, f"log the length instead of the text: {extra}"
