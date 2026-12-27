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
        "backup run --every",
        "run serve",  # a shell payload on a remote host, not our subcommand
        "file add serve /srv/serve",
    ],
)
def test_everything_else_still_leaves_a_trace_when_killed(line):
    assert not _service(line)
