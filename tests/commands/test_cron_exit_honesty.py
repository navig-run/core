"""`navig cron` reported every failure and exited 0.

All seven commands carried the same copied block — import requests, call, check
for 200, sniff for ConnectionError — and not one failure branch exited non-zero.
The consequence is a job that silently never runs:

    navig cron add "nightly backup" "0 2 * * *" "navig backup export"
    ⚠ Gateway is not running          <- exit 0

A provisioning script recorded a schedule that does not exist. 17 such paths.

These tests pin both directions: every failure exits 1, and the two answers that
are legitimately "successful but unwelcome" (an empty job list, a status query
that reports the service is down) still exit 0 — otherwise `raise Exit(1)`
everywhere would satisfy the failure half.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from navig.commands.cron import cron_app

pytestmark = pytest.mark.integration

runner = CliRunner()


def _response(status=200, payload=None, text=""):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.json.return_value = {"ok": True, "data": payload, "error": None}
    return r


def _patch_request(**kwargs):
    """Block the requests TRANSPORT, not one convenience wrapper.

    `requests.get` / `.post` / `.delete` / `.request` all funnel through
    `Session.request`, so patching there intercepts whichever the implementation
    happens to use. Patching `requests.request` alone was a real hazard, found by
    running these tests against origin/main (which calls `requests.get`): they did
    not intercept and **reached the operator's live gateway**, returning its actual
    job list. A test that silently talks to a real daemon is worse than a failing
    one — `cron remove`/`enable` would have been aimed at it too.
    """
    return patch("requests.sessions.Session.request", **kwargs)


# ── every failure path exits non-zero ─────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        ["add", "nightly", "0 2 * * *", "navig backup export"],
        ["list"],
        ["remove", "job-1"],
        ["run", "job-1"],
        ["enable", "job-1"],
        ["disable", "job-1"],
        ["status"],
    ],
)
def test_gateway_down_exits_non_zero(argv):
    """The operation did not happen, so the command must not claim success."""
    import requests

    with _patch_request(side_effect=requests.exceptions.ConnectionError("refused")):
        res = runner.invoke(cron_app, argv)

    assert res.exit_code == 1, f"{argv} -> exit {res.exit_code}\n{res.output}"
    assert "gateway is not running" in res.output.lower()
    assert "navig gateway start" in res.output


@pytest.mark.parametrize(
    "argv",
    [
        ["add", "n", "hourly", "cmd"],
        ["list"],
        ["remove", "job-1"],
        ["run", "job-1"],
        ["enable", "job-1"],
        ["disable", "job-1"],
        ["status"],
    ],
)
def test_non_200_exits_non_zero(argv):
    with _patch_request(return_value=_response(status=500, text="boom")):
        res = runner.invoke(cron_app, argv)

    assert res.exit_code == 1, f"{argv} -> exit {res.exit_code}\n{res.output}"
    assert "HTTP 500" in res.output


def test_a_timeout_exits_non_zero_and_says_so():
    import requests

    with _patch_request(side_effect=requests.exceptions.Timeout()):
        res = runner.invoke(cron_app, ["add", "n", "hourly", "cmd"])

    assert res.exit_code == 1
    assert "did not answer" in res.output


def test_an_unreadable_200_is_not_reported_as_an_empty_schedule():
    """A 200 whose body cannot be parsed must fail, not render as "No scheduled jobs".

    Degrading to `{}` here is how a broken gateway looks identical to an empty one.
    """
    bad = MagicMock()
    bad.status_code = 200
    bad.text = "<html>proxy error</html>"
    bad.json.side_effect = ValueError("not json")

    with _patch_request(return_value=bad):
        res = runner.invoke(cron_app, ["list"])

    assert res.exit_code == 1, res.output
    assert "could not be read" in res.output
    assert "No scheduled jobs" not in res.output


def test_a_job_that_ran_and_failed_exits_non_zero():
    """The CALL succeeded; the JOB failed. `cron run x && <next>` must stop."""
    with _patch_request(return_value=_response(payload={"success": False, "error": "boom"})):
        res = runner.invoke(cron_app, ["run", "job-1"])

    assert res.exit_code == 1, res.output
    assert "Job failed" in res.output


def test_missing_requests_exits_non_zero():
    """Two of the seven commands handled this; five gave a bare "Error:" at exit 0."""
    import builtins

    real_import = builtins.__import__

    def _no_requests(name, *a, **kw):
        if name == "requests":
            raise ImportError("no module named requests")
        return real_import(name, *a, **kw)

    with patch.object(builtins, "__import__", _no_requests):
        res = runner.invoke(cron_app, ["list"])

    assert res.exit_code == 1, res.output
    assert "requests" in res.output


# ── the two answers that are unwelcome but successful ──────────────────


def test_an_empty_job_list_still_exits_zero():
    with _patch_request(return_value=_response(payload={"jobs": []})):
        res = runner.invoke(cron_app, ["list"])

    assert res.exit_code == 0, res.output
    assert "No scheduled jobs" in res.output


def test_status_reporting_a_stopped_service_still_exits_zero():
    """The query SUCCEEDED — the answer is just "not running".

    Only an unanswerable query fails. Conflating the two would make
    `navig cron status` unusable for asking the question.
    """
    with _patch_request(return_value=_response(payload={"status": "stopped", "cron": {}})):
        res = runner.invoke(cron_app, ["status"])

    assert res.exit_code == 0, res.output
    assert "not running" in res.output


def test_the_happy_paths_still_exit_zero():
    with _patch_request(return_value=_response(payload={"id": "j1", "next_run": "soon"})):
        assert runner.invoke(cron_app, ["add", "n", "hourly", "cmd"]).exit_code == 0
    with _patch_request(return_value=_response(payload={"success": True, "output": "done"})):
        assert runner.invoke(cron_app, ["run", "j1"]).exit_code == 0
    with _patch_request(return_value=_response(payload={})):
        assert runner.invoke(cron_app, ["remove", "j1"]).exit_code == 0
        assert runner.invoke(cron_app, ["enable", "j1"]).exit_code == 0
        assert runner.invoke(cron_app, ["disable", "j1"]).exit_code == 0
    with _patch_request(
        return_value=_response(payload={"status": "running", "cron": {"jobs": 3}})
    ):
        assert runner.invoke(cron_app, ["status"]).exit_code == 0


def test_list_shows_the_job_id_rich_markup_used_to_eat():
    """`[job_8]` in a `ch.info` string is parsed as a Rich style tag and dropped.

    The id is the argument every other cron command takes (`remove`/`enable`/
    `disable`/`run`), so the listing showed you your jobs and hid the one field
    you need to act on them. Verified against the live gateway before the fix:
    `navig cron list` printed "✅  nightly" with an empty gap where `[job_8]`
    should have been.
    """
    payload = {
        "jobs": [
            {"id": "job_8", "name": "nightly", "schedule": "0 2 * * *",
             "next_run": "2026-07-31T02:00:00", "enabled": True},
            {"id": "job_9", "name": "paused one", "schedule": "hourly", "enabled": False},
        ]
    }
    with _patch_request(return_value=_response(payload=payload)):
        res = runner.invoke(cron_app, ["list"])

    assert res.exit_code == 0, res.output
    assert "job_8" in res.output, f"the job id was swallowed again:\n{res.output}"
    assert "job_9" in res.output
    assert "nightly" in res.output
    # The enabled/disabled distinction survives too.
    assert "●" in res.output and "○" in res.output


_UUID = "f02368b4-dd5d-48ec-827f-5f2147e00001"
_LONG_ID_JOBS = {
    "jobs": [
        {"id": "job_64", "name": "habit:review", "schedule": "0 10 1,10,20 * *",
         "next_run": "2027-01-01T10:00:00.123456", "enabled": True},
        {"id": _UUID, "name": "morning [mail] brief", "schedule": "40 8 * * *",
         "next_run": "2026-12-30T08:40:00", "enabled": True},
    ]
}


@pytest.mark.parametrize("width", ["80", "100", "170"])
def test_list_says_what_each_job_is_on_a_narrow_terminal(width):
    """One generated 36-character id pushed the Name column off an 80-column screen."""
    from io import StringIO

    from navig import console_helper

    console_helper._ensure_rich()

    out = StringIO()
    with _patch_request(return_value=_response(payload=_LONG_ID_JOBS)), patch.object(
        console_helper, "console", console_helper._SafeConsole(file=out, width=int(width))
    ):
        res = runner.invoke(cron_app, ["list"])
    assert res.exit_code == 0, res.output
    text = out.getvalue()
    assert "habit:review" in text
    assert "[mail]" in text  # not read as a style
    assert "f02368b4 " in text and _UUID not in text
    assert "2027-01-01 10:00 " in text
    assert "0 10 1,10,20 * *" in text


def test_list_json_keeps_the_full_ids():
    with _patch_request(return_value=_response(payload=_LONG_ID_JOBS)):
        res = runner.invoke(cron_app, ["list", "--json"])
    assert [j["id"] for j in json.loads(res.output)] == ["job_64", _UUID]


@pytest.mark.parametrize("verb", ["enable", "disable", "remove"])
def test_the_short_id_from_the_list_works(verb):
    with _patch_request(return_value=_response(payload=_LONG_ID_JOBS)) as req:
        res = runner.invoke(cron_app, [verb, "f02368b4"])
    assert res.exit_code == 0, res.output
    assert f"/cron/jobs/{_UUID}" in str(req.call_args)


def test_a_short_id_shared_by_two_jobs_is_refused():
    twins = {"jobs": [{"id": _UUID}, {"id": _UUID[:-1] + "2"}]}
    with _patch_request(return_value=_response(payload=twins)) as req:
        res = runner.invoke(cron_app, ["remove", "f02368b4"])
    assert res.exit_code == 2
    assert req.call_count == 1  # only the lookup


# ── `cron add --exec --timeout`: a local program, with room to finish ──


def test_add_exec_sends_the_prefixed_program_and_its_timeout():
    with _patch_request(return_value=_response(200, {"id": "j1"})) as req:
        result = runner.invoke(
            cron_app,
            [
                "add",
                "nightly gates",
                "30 3 * * *",
                "node scripts/nightly-gates.mjs",
                "--exec",
                "--timeout",
                "3600",
            ],
        )
    assert result.exit_code == 0, result.output
    body = req.call_args.kwargs["json"]
    assert body["command"] == "NAVIG_EXEC:node scripts/nightly-gates.mjs"
    assert body["timeout"] == 3600


def test_add_without_exec_leaves_the_command_and_the_default_timeout_alone():
    with _patch_request(return_value=_response(200, {"id": "j1"})) as req:
        result = runner.invoke(cron_app, ["add", "disk", "hourly", "navig host monitor disk"])
    assert result.exit_code == 0, result.output
    body = req.call_args.kwargs["json"]
    assert body["command"] == "navig host monitor disk"
    assert "timeout" not in body


def test_add_exec_with_nothing_to_run_is_refused():
    with _patch_request(return_value=_response(200, {"id": "j1"})) as req:
        result = runner.invoke(cron_app, ["add", "empty", "hourly", "   ", "--exec"])
    assert result.exit_code == 2
    req.assert_not_called()


def test_run_waits_for_the_jobs_own_timeout():
    """`cron add --timeout 3600` is allowed; `cron run` gave up at a fixed 300s."""
    responses = [
        _response(payload={"id": "j1", "timeout_seconds": 3600}),
        _response(payload={"success": True, "output": "done"}),
    ]
    with _patch_request(side_effect=responses) as req:
        res = runner.invoke(cron_app, ["run", "j1"])

    assert res.exit_code == 0, res.output
    run_call = req.call_args_list[-1]
    assert "/cron/jobs/j1/run" in str(run_call)
    assert run_call.kwargs["timeout"] >= 3600


def test_status_with_a_null_cron_section_reports_not_initialized():
    """HTTP is up before `_start_cron()` finishes: `/status` answers `"cron": null`."""
    with _patch_request(return_value=_response(payload={"status": "running", "cron": None})):
        res = runner.invoke(cron_app, ["status"])

    assert res.exit_code == 0, res.output
    assert "not initialized" in res.output
    assert "Cron service is running" not in res.output
