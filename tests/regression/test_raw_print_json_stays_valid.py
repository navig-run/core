"""raw_print redacts a JSON document value by value, so it stays valid JSON.

Regression: `navig host all --json` piped a result whose stdout held escaped
JSON (`{\\"token\\": \\"x\\"}`). The text patterns ran over the serialized
document and spliced `***REDACTED***` into an escape sequence, producing
`\\***REDACTED***` — a document json.loads refuses. A progress line on stdout
broke the same pipe.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from navig.console_helper import _redact_raw_output, raw_print


@pytest.mark.parametrize("stdout", ["secret\tAUTH=x", '-p "x"'])
def test_redaction_never_breaks_the_document(capsys, stdout):
    # Old path: `\tAUTH=x` became `\***REDACTED***` (an invalid escape) and
    # `-p "x"` swallowed the closing quote of the JSON string.
    raw_print(json.dumps([{"host": "a", "stdout": stdout}], indent=2))
    parsed = json.loads(capsys.readouterr().out)
    assert "***REDACTED***" in parsed[0]["stdout"]


def test_escaped_secret_inside_a_string_value_is_redacted(capsys):
    # Old path: escaped quotes hid the field from the JSON-field pattern, so
    # the secret went to stdout in full.
    payload = [{"host": "a", "stdout": json.dumps({"token": "abc123secret"}), "rc": 0}]
    raw_print(json.dumps(payload, indent=2))
    out = capsys.readouterr().out
    parsed = json.loads(out)  # raised before the fix
    assert "abc123secret" not in out
    assert "***REDACTED***" in parsed[0]["stdout"]


def test_sensitive_field_value_is_replaced():
    out = _redact_raw_output(json.dumps({"password": "hunter2", "user": "bob"}))
    data = json.loads(out)
    assert data == {"password": "***REDACTED***", "user": "bob"}


def test_provider_key_in_a_value_is_redacted():
    key = "ghp_" + "A" * 30
    data = json.loads(_redact_raw_output(json.dumps({"note": f"use {key}"})))
    assert key not in data["note"]


def test_clean_document_is_byte_identical():
    text = json.dumps({"host": "web1", "stdout": "up 3 days", "rc": 0}, indent=4)
    assert _redact_raw_output(text) == text


def test_indent_is_preserved_when_redacting():
    text = json.dumps({"a": {"password": "x"}}, indent=4)
    out = _redact_raw_output(text)
    assert out.splitlines()[1].startswith("    ")
    assert json.loads(out)["a"]["password"] == "***REDACTED***"


def test_non_json_text_keeps_text_redaction():
    assert "hunter2" not in _redact_raw_output("PASSWORD=hunter2 done")
    assert _redact_raw_output("{not json PASSWORD=hunter2") != "{not json PASSWORD=hunter2"


def test_host_all_json_stdout_is_one_document(monkeypatch):
    from navig.commands import host as host_mod

    monkeypatch.setattr(host_mod.config_manager, "list_hosts", lambda: ["web1"])

    class _Ops:
        def __init__(self, _cm):
            pass

        def execute_command_parallel(self, command, hosts, timeout=30):
            return [
                {
                    "host": "web1",
                    "returncode": 0,
                    "stdout": json.dumps({"token": "abc123secret"}),
                    "stderr": "",
                    "error": None,
                    "latency_ms": 5,
                }
            ]

    import navig.remote as remote_mod

    monkeypatch.setattr(remote_mod, "RemoteOperations", _Ops)

    import typer

    app = typer.Typer()
    app.command()(host_mod.host_all)
    result = CliRunner().invoke(app, ["uptime", "--json", "-y"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data[0]["host"] == "web1"
    assert "abc123secret" not in result.stdout
    assert "Running on" in result.stderr
