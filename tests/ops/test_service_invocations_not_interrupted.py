"""A service that was stopped is not an operation that was interrupted.

135 of the 138 "interrupted operations" doctor reported on one workstation were
``navig mcp serve`` processes whose client had closed its session (2026-12-25).
"""

from __future__ import annotations

import shlex

import pytest

from navig.cli.middleware import _is_service_invocation, extract_non_global_tokens

pytestmark = pytest.mark.unit


def _service(line: str) -> bool:
    argv = shlex.split(line)
    return _is_service_invocation(extract_non_global_tokens(argv), argv)


@pytest.mark.parametrize(
    "line",
    [
        "mcp serve --transport stdio",
        "mcp serve --transport stdio --only recall",
        "os serve --dir /srv/os",
        "--host web1 mcp serve",
        "email watch --space company --all --yes --every 5",
        "email watch --every=5",
        "missions work --loop --interval 30 --url http://127.0.0.1:8789 --node-id brain",
        "devhost up --all",
    ],
)
def test_long_running_servers_are_services(line):
    assert _service(line)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "serve",
        "db drop shop",
        "email watch",  # one pass, repeated by a scheduler
        "backup watch /srv/backups",
        "missions work",  # claims one mission and ends
        "missions work --once",
        "devhost add shop.test",
        "docker up",
        "backup run --every",
        "run serve",  # a shell payload on a remote host, not our subcommand
        "file add serve /srv/serve",
    ],
)
def test_everything_else_still_leaves_a_trace_when_killed(line):
    assert not _service(line)


@pytest.mark.parametrize(
    ("line", "leaves_a_marker"),
    [("repo gates --prs", False), ("host list", False), ("db drop shop", True)],
)
def test_only_work_that_can_be_lost_leaves_an_in_flight_marker(monkeypatch, line, leaves_a_marker):
    """75 of 316 "never completed" operations were `navig repo gates`, a live view somebody closed."""
    from types import SimpleNamespace

    from navig import operation_recorder
    from navig.cli import middleware

    marked: list[str] = []
    recorder = SimpleNamespace(
        start_operation=lambda **kw: SimpleNamespace(**kw),
        mark_inflight=lambda record: marked.append(record.command),
    )
    monkeypatch.setattr(operation_recorder, "get_operation_recorder", lambda: recorder)
    monkeypatch.setattr(middleware, "_register_operation_complete_atexit", lambda ctx: None)
    monkeypatch.setattr(middleware, "_install_sigterm_completer", lambda ctx: None)
    monkeypatch.setattr(middleware.sys, "argv", ["navig", *shlex.split(line)])
    ctx = SimpleNamespace(obj={})
    middleware.init_operation_recorder(ctx, None, None, False)
    assert "_operation_record" in ctx.obj
    assert bool(marked) is leaves_a_marker
