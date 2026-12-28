"""Standing goals: an objective worked on a schedule, one mission per cycle, until met.

Pins the parts that make it safe to leave running: a cycle is claimed atomically in
the goal's own row (so cron + a manual run + a second daemon cannot double-run it),
it always runs AUTO under the read-only grant (never a per-cycle approval page), it
ends by itself (DONE / max cycles / repeated failure) and removes its own schedule,
and an operator's pause during a cycle is not undone by the cycle finishing.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from navig.contracts.mission import MissionStatus
from navig.contracts.store import RuntimeStore
from navig.missions import standing_goals as sg
from navig.store.board import BoardStore


@pytest.fixture
def board(tmp_path):
    return BoardStore(tmp_path / "board.db")


@pytest.fixture
def calls(monkeypatch):
    """Record schedule/unschedule/notify instead of touching the live cron store."""
    rec: dict[str, list] = {"unschedule": [], "schedule": [], "digest": []}
    jobs: set[str] = set()  # which goals hold a cron job, like the live store

    def fake_unschedule(gid):
        rec["unschedule"].append(gid)
        had = gid in jobs
        jobs.discard(gid)
        return int(had)

    def fake_schedule(goal):
        rec["schedule"].append(goal["id"])
        jobs.add(goal["id"])
        return {"id": "job_1", "next_run": "2026-12-13T18:00:00"}

    monkeypatch.setattr(sg, "unschedule", fake_unschedule)
    monkeypatch.setattr(sg, "schedule", fake_schedule)
    monkeypatch.setattr(sg, "find_job", lambda gid: {"id": "job_1"} if gid in jobs else None)
    monkeypatch.setattr(sg, "next_run_of", lambda gid: None)

    async def fake_dispatch(type_key, title, body="", **kw):
        rec["digest"].append({"type": type_key, "title": title, "body": body, **kw})
        return {}

    monkeypatch.setattr("navig.notify.router.dispatch", fake_dispatch)
    return rec


class FakeExecutor:
    """Stands in for MissionExecutor: records the mission, finishes it with `outcome`."""

    def __init__(self, tmp_path, outcomes):
        self.store = RuntimeStore(tmp_path / "rt")
        self.outcomes = list(outcomes)
        self.missions = []

    async def run_to_completion(self, mission):
        self.missions.append(mission)
        self.store.create_mission(mission)
        mission.start()
        kind, text = self.outcomes.pop(0)
        if kind == "raise":
            raise RuntimeError(text)
        self.store.complete_mission(
            mission.mission_id, succeeded=(kind == "ok"),
            result=text if kind == "ok" else None, error=None if kind == "ok" else text,
        )
        return mission


def _goal(board, **kw):
    kw.setdefault("objective", "keep disk usage under 80%")
    kw.setdefault("every", "every 1 hours")
    return board.create_pursuit(kw.pop("title", "disk"), **kw)


# ── store ────────────────────────────────────────────────────────────────────


def test_v4_database_migrates_and_keeps_its_goals(tmp_path):
    db = tmp_path / "board.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
        INSERT INTO schema_version VALUES (4);
        CREATE TABLE board_goal (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '#6366f1', space TEXT,
            status TEXT NOT NULL DEFAULT 'active', sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO board_goal(id, title, created_at, updated_at)
            VALUES ('g1', 'Ship v2', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store = BoardStore(db)

    # Actual == declared, with no trailing literal: a pinned `== 5` went red on main when
    # v5 -> v6 landed. A v4 database must still reach whatever the current version is.
    assert store.get_schema_version() == BoardStore.SCHEMA_VERSION
    old = store.get_goal("g1")
    assert old["title"] == "Ship v2"
    assert old["objective"] is None and old["cycles_run"] == 0
    assert store.list_pursuits() == []  # a plain board goal is not a standing goal
    # Re-opening an already-migrated database is a no-op, not a duplicate-column crash.
    assert BoardStore(db).get_goal("g1")["title"] == "Ship v2"


def test_generic_goal_patch_cannot_touch_pursuit_fields(board):
    goal = _goal(board)
    board.update_goal(goal["id"], {"grant_scope": "full", "cycles_run": 0, "max_cycles": 9999})
    after = board.get_goal(goal["id"])
    assert after["grant_scope"] == "readonly"
    assert after["max_cycles"] == 24


def test_a_cycle_can_be_claimed_once(board):
    goal = _goal(board)
    now = datetime.now(UTC)
    stamp, stale = sg._iso(now), sg._iso(now - sg.CLAIM_STALE_AFTER)

    assert board.claim_pursuit_cycle(goal["id"], now=stamp, stale_before=stale) is True
    assert board.claim_pursuit_cycle(goal["id"], now=stamp, stale_before=stale) is False


def test_a_claim_left_by_a_dead_run_can_be_taken_over(board):
    goal = _goal(board)
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    assert board.claim_pursuit_cycle(goal["id"], now=sg._iso(long_ago), stale_before=sg._iso(long_ago - timedelta(hours=1)))

    now = datetime.now(UTC)
    assert board.claim_pursuit_cycle(goal["id"], now=sg._iso(now), stale_before=sg._iso(now - sg.CLAIM_STALE_AFTER))


def test_a_paused_goal_cannot_be_claimed(board):
    goal = _goal(board)
    board.set_pursuit_state(goal["id"], "paused")
    now = datetime.now(UTC)
    assert not board.claim_pursuit_cycle(goal["id"], now=sg._iso(now), stale_before=sg._iso(now))


# ── verdict parsing ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text,done",
    [
        ("All three drives are under 60%.\nSTATUS: DONE", True),
        ("Still at 85%.\n\nSTATUS: CONTINUE", False),
        ("report\n**STATUS: DONE**", True),
        ("report\n`STATUS: done`", True),
        ("I will say STATUS: DONE later\nSTATUS: CONTINUE", False),  # the LAST line wins
        ("no status line at all", False),  # silence continues; never a silent stop
    ],
)
def test_parse_status(text, done):
    got_done, _report = sg.parse_status(text)
    assert got_done is done


def test_parse_status_strips_the_status_line_from_the_report():
    done, report = sg.parse_status("Backups at 42%.\nSTATUS: DONE")
    assert done and report == "Backups at 42%."


# ── one cycle ────────────────────────────────────────────────────────────────


async def test_done_cycle_finishes_the_goal_and_removes_its_schedule(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Disk at 41%.\nSTATUS: DONE")])

    out = await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "done"
    assert after["cycles_run"] == 1
    assert after["last_report"] == "Disk at 41%."
    assert after["last_receipt_id"] and after["cycle_started_at"] is None
    assert calls["unschedule"] == [goal["id"]]
    assert calls["digest"][0]["type"] == "goal_digest"
    assert "cycle 1" in out and after["last_receipt_id"] in out


async def test_every_cycle_runs_auto_under_the_goal_capability(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Nothing new.\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    mission = ex.missions[0]
    assert mission.capability == "goal"
    assert mission.metadata["autonomy"] == "auto"
    assert mission.metadata["goal_id"] == goal["id"]
    assert "READ-ONLY" in mission.payload["message"]
    assert goal["objective"] in mission.payload["message"]


def test_executor_never_asks_approval_for_a_goal_cycle():
    from navig.contracts.mission import Mission
    from navig.missions.executor import Autonomy, MissionExecutor

    ex = MissionExecutor(None, store=RuntimeStore.__new__(RuntimeStore))
    assert ex._resolve_autonomy(Mission(title="x", capability="goal")) == Autonomy.AUTO


async def test_continue_keeps_the_goal_active_and_feeds_the_next_prompt(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Disk at 85%.\nSTATUS: CONTINUE"), ("ok", "Nothing new.\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "active" and after["cycles_run"] == 2
    assert "Disk at 85%." in ex.missions[1].payload["message"]
    assert calls["unschedule"] == []


async def test_max_cycles_stops_the_goal(tmp_path, board, calls):
    goal = _goal(board, max_cycles=2)
    ex = FakeExecutor(tmp_path, [("ok", "Nothing new.\nSTATUS: CONTINUE")] * 2)

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "stopped"
    assert calls["unschedule"] == [goal["id"]]
    assert "2-cycle limit" in calls["digest"][-1]["body"]


async def test_three_failed_cycles_in_a_row_stop_the_goal(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("fail", "boom"), ("raise", "crash"), ("fail", "boom")])

    outs = [await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex) for _ in range(3)]

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "stopped" and after["fail_streak"] == 3
    assert "failed (2 of 3 in a row)" in outs[1]  # recorded, not raised to cron
    assert "crash" in calls["digest"][1]["body"]
    assert calls["unschedule"] == [goal["id"]]


async def test_a_success_resets_the_failure_streak(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("fail", "x"), ("fail", "x"), ("ok", "Nothing new.\nSTATUS: CONTINUE"), ("fail", "x")])

    for _ in range(4):
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "active" and after["fail_streak"] == 1


async def test_a_running_cycle_blocks_a_second_one(tmp_path, board, calls):
    goal = _goal(board)
    now = datetime.now(UTC)
    board.claim_pursuit_cycle(goal["id"], now=sg._iso(now), stale_before=sg._iso(now - sg.CLAIM_STALE_AFTER))
    ex = FakeExecutor(tmp_path, [])

    out = await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    assert out.startswith("skipped") and ex.missions == []


async def test_pausing_during_a_cycle_is_not_undone_by_it(tmp_path, board, calls):
    goal = _goal(board)

    class PausingExecutor(FakeExecutor):
        async def run_to_completion(self, mission):
            board.set_pursuit_state(goal["id"], "paused")  # the operator, mid-cycle
            return await super().run_to_completion(mission)

    ex = PausingExecutor(tmp_path, [("ok", "Nothing new.\nSTATUS: CONTINUE")])
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "paused"
    assert after["cycles_run"] == 1


async def test_a_deleted_goal_removes_its_orphan_schedule(tmp_path, board, calls):
    out = await sg.run_goal_cycle(None, "nope", store=board, executor=FakeExecutor(tmp_path, []))
    assert out.startswith("skipped") and calls["unschedule"] == ["nope"]


async def test_cycle_leaves_a_receipt_through_the_real_executor(tmp_path, board, calls, monkeypatch):
    from navig.missions.executor import MissionExecutor

    monkeypatch.setattr("navig.license.device_keys._device_key_path", lambda: tmp_path / "k" / "device.key")
    ex = MissionExecutor(None, store=RuntimeStore(tmp_path / "rt"))

    async def fake_agent(mission):
        return "Checked 3 drives.\nSTATUS: DONE"

    async def no_verdict(mission):
        return None

    monkeypatch.setattr(ex, "_run_agent", fake_agent)
    monkeypatch.setattr(ex, "_verify_mission", no_verdict)
    goal = _goal(board)

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    receipt = ex.store.get_receipt(after["last_receipt_id"])
    assert receipt is not None and receipt.outcome.value == "succeeded"
    assert after["run_state"] == "done"
    from navig.license.device_keys import verify_receipt_dict

    assert verify_receipt_dict(receipt.to_dict()) == (True, "ok")  # every cycle is provable
    assert ex.store.get_mission(receipt.mission_id).status == MissionStatus.SUCCEEDED


# ── scheduler hook ───────────────────────────────────────────────────────────


async def test_cron_dispatches_goal_commands_to_the_cycle_runner(tmp_path, monkeypatch):
    from navig.scheduler.cron_service import CronJob, CronService

    seen = []

    async def fake_cycle(gateway, goal_id, **kw):
        seen.append(goal_id)
        return "cycle 1: active"

    monkeypatch.setattr(sg, "run_goal_cycle", fake_cycle)
    svc = CronService(None, tmp_path)
    svc.gateway = object()  # a live gateway, without registering a global service
    job = CronJob(id="j", name=sg.cron_name("abc"), schedule="every 1 hours", command=sg.cron_command("abc"))

    assert await svc._execute_job_command(job) == "cycle 1: active"
    assert seen == ["abc"]


# ── CLI ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [("6h", "every 6 hours"), ("30m", "every 30 minutes"), ("1d", "every 1 days"),
     ("daily at 9am", "daily at 9am"), ("*/5 * * * *", "*/5 * * * *")],
)
def test_every_shorthand(raw, expected):
    from navig.commands.goal import _normalize_every

    assert _normalize_every(raw) == expected


def test_cli_add_list_pause_resume_remove(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    run = CliRunner().invoke

    added = run(cli.goal_app, ["add", "Keep backups fresh", "--every", "6h", "--json"])
    assert added.exit_code == 0, added.output
    gid = json.loads(added.output)["id"]
    assert calls["schedule"] == [gid]
    assert board.get_goal(gid)["every"] == "every 6 hours"

    listed = json.loads(run(cli.goal_app, ["list", "--json"]).output)
    assert [g["id"] for g in listed] == [gid]

    assert run(cli.goal_app, ["pause", gid[:6]]).exit_code == 0
    assert board.get_goal(gid)["run_state"] == "paused" and calls["unschedule"] == [gid]
    assert run(cli.goal_app, ["pause", gid]).exit_code == 1  # already paused

    assert run(cli.goal_app, ["resume", gid]).exit_code == 0
    assert board.get_goal(gid)["run_state"] == "active" and calls["schedule"] == [gid, gid]

    assert run(cli.goal_app, ["remove", gid, "--yes"]).exit_code == 0
    assert board.get_goal(gid) is None


def test_cli_rejects_a_bad_schedule_and_an_unknown_grant(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    run = CliRunner().invoke

    assert run(cli.goal_app, ["add", "x", "--every", "whenever"]).exit_code == 1
    assert run(cli.goal_app, ["add", "x", "--grant", "root"]).exit_code == 1
    assert board.list_pursuits() == [] and calls["schedule"] == []


def test_cli_does_not_leave_a_goal_nothing_will_run(board, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    def broken_schedule(goal):
        raise OSError("scheduler store locked")

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(sg, "schedule", broken_schedule)

    result = CliRunner().invoke(cli.goal_app, ["add", "Keep backups fresh"])

    assert result.exit_code == 1
    assert board.list_pursuits() == []


# ── the report, the verdict line and what a failure leaves behind ────────────


def test_the_verdict_line_may_carry_a_note():
    # The prompt used to show the line WITH a note; a model that copied it was read as
    # CONTINUE on every cycle and the goal could never finish.
    done, report = sg.parse_status("Disk at 41%.\nSTATUS: DONE      (the objective is met, or nothing further is possible)")
    assert done and report == "Disk at 41%."
    assert sg.parse_status("x\nSTATUS: CONTINUE — more cycles are needed")[0] is False
    assert sg.parse_status("x\n**STATUS:** DONE.")[0] is True


def test_the_verdict_line_never_swallows_the_line_after_it():
    done, report = sg.parse_status("STATUS: CONTINUE\n- a bullet the report still needs")
    assert not done and report == "- a bullet the report still needs"


def test_the_prompt_asks_for_a_bare_verdict_line():
    prompt = sg.build_prompt({"objective": "x", "max_cycles": 5}, 1)
    for line in prompt.splitlines():
        if line.strip().upper().startswith("STATUS:"):
            raise AssertionError(f"the prompt shows a status line a model could copy: {line!r}")
    assert "STATUS: DONE" in prompt and "STATUS: CONTINUE" in prompt
    assert "**Needs you**" in prompt


def test_the_prompt_tells_a_goal_to_act_on_its_own_default():
    """A live cycle named its default for two choices, then waited a week for an answer."""
    prompt = sg.build_prompt({"objective": "x", "max_cycles": 5}, 1)
    assert "If you can name a default, it is not a question" in prompt
    assert "if they do not answer" not in prompt
    assert "Save a result worth keeping as soon as you have it" in prompt


def test_clip_cuts_on_a_line_and_says_so():
    text = "\n".join(f"line {n} of the report" for n in range(200))
    out = sg.clip(text, 300, "cut")
    assert len(out) <= 300
    assert out.endswith("… (cut)")
    assert out.splitlines()[-2].startswith("line ") and out.splitlines()[-2].endswith("of the report")
    assert sg.clip("short", 300) == "short"


async def test_a_failed_cycle_keeps_the_last_good_report_as_the_goals_memory(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Disk at 85%.\nSTATUS: CONTINUE"), ("fail", "turn_limit"), ("ok", "Nothing new.\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["last_report"] == "Disk at 85%."
    assert "turn_limit" in after["last_error"] and after["fail_streak"] == 1

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    third = ex.missions[2].payload["message"]
    assert "Disk at 85%." in third and "turn_limit" in third
    assert board.get_goal(goal["id"])["last_error"] == ""  # a good cycle clears it


async def test_the_digest_is_a_card_with_the_goals_controls(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "**Found**\n- disk at 85%\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    sent = calls["digest"][0]
    assert "disk at 85%" in sent["card"].classic_html()
    data = [b["callback_data"] for row in sent["keyboard"] for b in row]
    assert f"cd:goal:pause:{goal['id']}" in data and f"cd:goal:full:{goal['id']}" in data


async def test_a_long_report_is_never_cut_mid_word(tmp_path, board, calls):
    goal = _goal(board)
    report = "\n".join(f"- finding {n} with several words in it" for n in range(400))
    ex = FakeExecutor(tmp_path, [("ok", report + "\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    body = calls["digest"][0]["body"]
    kept = board.get_goal(goal["id"])["last_report"]
    for text in (body.split("\nReceipt:")[0], kept):
        lines = text.splitlines()
        assert lines[-1].startswith("… (cut")
        assert all(line.endswith("words in it") for line in lines[:-1])
    assert len(kept) <= sg.REPORT_KEEP_CHARS


async def test_a_cycle_cancelled_at_the_cycle_timeout_is_recorded_and_reported(
    tmp_path, board, calls, monkeypatch
):
    import asyncio

    goal = _goal(board)
    # Any cancellation now counts as "the cycle timeout fired".
    monkeypatch.setattr(sg, "CYCLE_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(sg, "_TIMEOUT_SLACK_SECONDS", 0)

    class Hangs(FakeExecutor):
        async def run_to_completion(self, mission):
            await asyncio.sleep(60)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            sg.run_goal_cycle(None, goal["id"], store=board, executor=Hangs(tmp_path, [])), timeout=0.05
        )

    after = board.get_goal(goal["id"])
    assert after["cycles_run"] == 1 and after["fail_streak"] == 1
    assert after["cycle_started_at"] is None  # the next cycle is not told "already running"
    assert "timed out" in after["last_error"]
    assert "timed out" in calls["digest"][0]["body"]


async def test_a_cycle_interrupted_by_a_shutdown_is_given_back_not_counted(tmp_path, board, calls):
    import asyncio

    goal = _goal(board)

    class Hangs(FakeExecutor):
        async def run_to_completion(self, mission):
            await asyncio.sleep(60)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            sg.run_goal_cycle(None, goal["id"], store=board, executor=Hangs(tmp_path, [])), timeout=0.05
        )

    after = board.get_goal(goal["id"])
    assert after["cycles_run"] == 0 and after["fail_streak"] == 0
    assert after["cycle_started_at"] is None
    assert calls["digest"] == []


async def test_a_cycle_that_cannot_be_recorded_releases_its_claim(tmp_path, board, calls, monkeypatch):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Nothing new.\nSTATUS: CONTINUE")])

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(board, "finish_pursuit_cycle", broken)

    with pytest.raises(sqlite3.OperationalError):
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    assert board.get_goal(goal["id"])["cycle_started_at"] is None


def test_a_v6_database_gains_last_error_and_keeps_its_goals(tmp_path):
    db = tmp_path / "board.db"
    store = BoardStore(db)
    goal = _goal(store)
    store.close() if hasattr(store, "close") else None
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE board_goal DROP COLUMN last_error")
    conn.execute("UPDATE schema_version SET version = 6")
    conn.commit()
    conn.close()

    reopened = BoardStore(db)

    assert reopened.get_schema_version() == BoardStore.SCHEMA_VERSION
    assert reopened.get_goal(goal["id"])["last_error"] == ""
    # A second open is a no-op, not a duplicate-column crash.
    assert BoardStore(db).get_goal(goal["id"])["title"] == "disk"


def test_a_goal_cycle_gets_a_larger_turn_budget_than_other_missions():
    from types import SimpleNamespace

    from navig.contracts.mission import Mission
    from navig.missions.executor import MissionExecutor

    ex = MissionExecutor(None, store=RuntimeStore.__new__(RuntimeStore))
    assert ex._max_iterations_for(Mission(title="x", capability="goal")) == 16
    assert ex._max_iterations_for(Mission(title="x", capability="agentic")) == ex.max_iterations

    cfg = SimpleNamespace(global_config={"missions": {"max_iterations": 8, "goal": {"max_iterations": "30"}}})
    tuned = MissionExecutor(SimpleNamespace(config_manager=cfg), store=RuntimeStore.__new__(RuntimeStore))
    assert tuned._max_iterations_for(Mission(title="x", capability="goal")) == 30


# ── BLOCKED, resume after failures, history, tidy, timeouts ──────────────────


def test_blocked_is_a_third_verdict():
    assert sg.parse_verdict("**Needs you**\n- sign in\nSTATUS: BLOCKED") == ("blocked", "**Needs you**\n- sign in")
    assert sg.parse_verdict("no verdict here")[0] == "continue"
    assert sg.parse_status("x\nSTATUS: BLOCKED") == (False, "x")
    assert "STATUS: BLOCKED" in sg.build_prompt({"title": "t", "max_cycles": 3}, 1)


async def test_a_blocked_goal_pauses_itself_and_its_card_stays(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "**Needs you**\n- create the ANTS account\nSTATUS: BLOCKED")] * 2)

    first = await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert "works on something else" in first and board.get_goal(goal["id"])["run_state"] == "active"
    calls["digest"].clear()
    outcome = await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["run_state"] == "paused" and after["fail_streak"] == 0
    assert "create the ANTS account" in after["last_report"]
    assert calls["unschedule"] == []  # it keeps its schedule, to remind the operator
    assert "waiting on you" in outcome
    sent = calls["digest"][0]
    assert sent["data"]["tidy"] is False
    labels = [b["text"] for row in sent["keyboard"] for b in row]
    assert any("Resume" in label for label in labels)


async def test_only_a_report_that_asks_nothing_is_tidied(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [
        ("ok", "**Found**\n- disk at 60%\nSTATUS: CONTINUE"),
        ("ok", "**Needs you**\n- nothing\n**Found**\n- disk at 61%\nSTATUS: CONTINUE"),
        ("ok", "**Needs you**\n- free 20 GB on /var\nSTATUS: CONTINUE"),
        ("fail", "turn_limit"),
    ])
    for _ in range(4):
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    kept = [d["data"].get("tidy") for d in calls["digest"]]
    assert kept == [None, None, False, False]


async def test_an_empty_report_is_a_failed_cycle_and_keeps_the_memory(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Disk at 85%.\nSTATUS: CONTINUE"), ("ok", "STATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert after["last_report"] == "Disk at 85%."
    assert "without a report" in after["last_error"] and after["fail_streak"] == 1


async def test_a_goal_stopped_by_failures_can_be_resumed_with_a_clean_streak(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("fail", "x")] * 3 + [("fail", "x")])
    for _ in range(3):
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    stopped = board.get_goal(goal["id"])
    assert stopped["run_state"] == "stopped" and sg.can_resume(stopped)

    resumed, why = sg.resume_goal(goal["id"], store=board)

    assert why == "" and resumed["run_state"] == "active" and resumed["fail_streak"] == 0
    assert calls["schedule"] == [goal["id"]]
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert board.get_goal(goal["id"])["run_state"] == "active"  # one failure, not a fourth


def test_a_goal_that_used_all_its_cycles_cannot_be_resumed(board, calls):
    goal = _goal(board, max_cycles=1)
    board.finish_pursuit_cycle(
        goal["id"], succeeded=True, report="r", receipt_id=None, run_state="stopped", finished_at="2026-01-01T00:00:00.000000Z"
    )

    resumed, why = sg.resume_goal(goal["id"], store=board)

    assert resumed is None and "all 1 of its cycles" in why
    assert calls["schedule"] == []


def test_a_resume_that_cannot_be_scheduled_leaves_the_goal_paused(board, calls, monkeypatch):
    goal = _goal(board)
    sg.pause_goal(goal["id"], store=board)

    def broken(goal):
        raise RuntimeError("scheduler down")

    monkeypatch.setattr(sg, "schedule", broken)
    with pytest.raises(RuntimeError):
        sg.resume_goal(goal["id"], store=board)

    assert board.get_goal(goal["id"])["run_state"] == "paused"


async def test_the_cycle_mission_ends_before_crons_timeout(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "ok.\nSTATUS: CONTINUE")] * 2)
    ex.default_timeout = 3600.0

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert ex.missions[0].timeout_secs == sg.MISSION_TIMEOUT_SECONDS < sg.CYCLE_TIMEOUT_SECONDS

    ex.default_timeout = 300.0
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert ex.missions[1].timeout_secs == 300.0


def _file_a_half_sentence(board, goal_id, text="Good, the space exists. Let me check the revenue there:"):
    """The state a goal was left in before unfinished runs were refused."""
    board._write("UPDATE board_goal SET last_report = ? WHERE id = ?", (text, goal_id))


async def test_a_goal_whose_stored_report_is_unusable_starts_from_its_last_real_one(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [
        ("ok", "**Found**\n- Store listing is live, no sales yet\nSTATUS: CONTINUE"),
        ("fail", "turn_limit: ran out of turns"),
        ("ok", "**Found**\n- nothing new\nSTATUS: CONTINUE"),
    ])
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    _file_a_half_sentence(board, goal["id"])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    prompt = ex.missions[-1].payload["message"]
    assert "Store listing is live, no sales yet" in prompt
    assert "Let me check the revenue there" not in prompt


async def test_the_operators_answer_survives_a_recovered_report(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "**Needs you**\n- choose the route\nSTATUS: CONTINUE")])
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    _file_a_half_sentence(board, goal["id"], f"Let me look:\n\n{sg.ANSWER_HEADING}\ncandidat libre")

    seen = sg.with_recovered_memory(board.get_goal(goal["id"]), store=ex.store)

    report, answers = sg.split_answers(seen["last_report"])
    assert "choose the route" in report and answers == ["candidat libre"]


def test_a_goal_with_a_usable_report_never_reads_its_history(board, monkeypatch):
    goal = {**_goal(board), "cycles_run": 3, "last_report": "**Found**\n- disk at 71%"}
    monkeypatch.setattr(sg, "history", lambda *a, **kw: pytest.fail("history was read"))

    assert sg.with_recovered_memory(goal) is goal


def test_an_unreadable_history_never_stops_a_cycle_from_being_prepared(board, monkeypatch):
    goal = {**_goal(board), "cycles_run": 3, "last_report": "Let me check:"}

    def broken(*a, **kw):
        raise OSError("runtime store is locked")

    monkeypatch.setattr(sg, "history", broken)

    assert sg.with_recovered_memory(goal) is goal
    assert "Let me check" not in sg.build_prompt(goal, 4)


async def test_history_marks_a_run_that_ended_on_a_half_sentence_as_not_reported(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [
        ("ok", "**Found**\n- one\nSTATUS: CONTINUE"),
        ("ok", "Good, it exists. Let me check there:"),
    ])
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    by_cycle = {row["cycle"]: row["reported"] for row in sg.history(goal["id"], store=ex.store)}

    assert by_cycle == {1: True, 2: False}


def test_cli_show_prints_the_last_real_report_when_the_stored_one_is_unusable(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    goal = _goal(board)
    _file_a_half_sentence(board, goal["id"])
    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(sg, "find_job", lambda gid: None)
    monkeypatch.setattr(
        sg, "recover_report", lambda g, **kw: {"cycle": 3, "report": "**Found**\n- Store listing is live"}
    )

    out = CliRunner().invoke(cli.goal_app, ["show", goal["id"]]).output

    assert "Last good report (cycle 3)" in out and "Store listing is live" in out
    assert "No cycle has produced a report yet" not in out


async def test_history_lists_each_cycle_with_its_own_report(tmp_path, board, calls):
    goal, other = _goal(board), _goal(board, title="other")
    ex = FakeExecutor(tmp_path, [
        ("ok", "first report\nSTATUS: CONTINUE"), ("fail", "turn_limit"),
        ("ok", "elsewhere\nSTATUS: CONTINUE"), ("ok", "third report\nSTATUS: BLOCKED"),
    ])
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, other["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    rows = sg.history(goal["id"], store=ex.store)

    assert sorted(r["cycle"] for r in rows) == [1, 2, 3]
    by_cycle = {r["cycle"]: r for r in rows}
    assert by_cycle[1]["report"] == "first report" and by_cycle[1]["verdict"] == "continue"
    assert by_cycle[2]["status"] == "failed" and by_cycle[2]["error"] == "turn_limit"
    assert by_cycle[3]["verdict"] == "blocked"
    assert len(sg.history(goal["id"], store=ex.store, limit=2)) == 2


def test_cli_history_prints_one_cycles_report(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    goal = _goal(board)
    rows = [
        {"cycle": 2, "status": "failed", "verdict": "", "started_at": "2026-12-01T18:00:00", "receipt_id": None,
         "error": "turn_limit", "report": ""},
        {"cycle": 1, "status": "succeeded", "verdict": "continue", "started_at": "2026-11-24T18:00:00",
         "receipt_id": "c3d76148-aaaa", "error": "", "report": "**Found**\n- disk at 85%"},
    ]
    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(sg, "history", lambda gid, limit=20: rows)
    runner = CliRunner()

    listed = runner.invoke(cli.goal_app, ["history", goal["id"]], env={"COLUMNS": "120"})
    assert listed.exit_code == 0 and "turn_limit" in listed.output and "c3d76148" in listed.output

    one = runner.invoke(cli.goal_app, ["history", goal["id"], "--cycle", "1"], env={"COLUMNS": "120"})
    assert one.exit_code == 0 and "disk at 85%" in one.output

    missing = runner.invoke(cli.goal_app, ["history", goal["id"], "--cycle", "9"])
    assert missing.exit_code == 1


async def test_cron_never_retries_a_goal_cycle(tmp_path, monkeypatch):
    """A failed goal job keeps its schedule: the 5-minute retry would run an extra cycle."""
    from datetime import datetime, timedelta

    from navig.scheduler.cron_service import CronJob, CronService, JobStatus

    async def broken_cycle(gateway, goal_id, **kw):
        raise RuntimeError("timed out")

    monkeypatch.setattr(sg, "run_goal_cycle", broken_cycle)
    svc = CronService(None, tmp_path)
    svc.gateway = SimpleGateway()
    goal_job = CronJob(id="g", name=sg.cron_name("abc"), schedule="every 6 hours", command=sg.cron_command("abc"))
    other = CronJob(id="o", name="other", schedule="every 6 hours", command="NAVIG_CHECKIN:nope")

    await svc._run_job_locked(goal_job)
    await svc._run_job_locked(other)

    soon = datetime.now() + timedelta(minutes=30)
    assert goal_job.last_status == JobStatus.FAILED and goal_job.next_run > soon
    assert other.last_status == JobStatus.FAILED and other.next_run < soon  # the control: others do retry


class SimpleGateway:
    event_queue = None


def test_cli_list_keeps_a_resumable_stopped_goal_in_view(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    failed, spent = _goal(board, title="failed-three"), _goal(board, title="used-up", max_cycles=1)
    for goal in (failed, spent):
        board.finish_pursuit_cycle(
            goal["id"], succeeded=False, report="x", receipt_id=None, run_state="stopped",
            finished_at="2026-12-01T18:00:00.000000Z",
        )
    monkeypatch.setattr(cli, "_store", lambda: board)

    out = CliRunner().invoke(cli.goal_app, ["list", "--json"])

    assert out.exit_code == 0
    assert failed["id"] in out.output and spent["id"] not in out.output


# ── grants ───────────────────────────────────────────────────────────────────


async def test_a_readonly_goal_runs_with_no_write_tools(tmp_path, board, calls):
    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", "Nothing new.\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    meta = ex.missions[0].metadata
    assert meta["grant"] == "readonly" and meta["write_tools"] == []
    # It may read the operator's notes and wiki; write_tools == [] is what refuses the writes.
    assert meta["toolset"] == ["core", "memory", "wiki"]


async def test_a_workspace_goal_is_offered_and_allowed_notes_wiki_and_tasks(tmp_path, board, calls):
    goal = _goal(board)
    changed, why = sg.set_grant(goal["id"], "workspace", store=board)
    assert changed["grant_scope"] == "workspace" and why == ""
    ex = FakeExecutor(tmp_path, [("ok", "Wrote a note.\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    mission = ex.missions[0]
    assert set(mission.metadata["write_tools"]) == {"memory_write", "wiki_write", "task_add", "task_done"}
    assert mission.metadata["toolset"] == ["core", "memory", "wiki", "tasks"]
    prompt = mission.payload["message"]
    assert "WORKSPACE grant" in prompt and "READ-ONLY" not in prompt
    assert "task_add" in prompt and "still refused" in prompt


def test_no_grant_lets_a_goal_delete_records():
    for tools in sg.GRANT_WRITE_TOOLS.values():
        assert not [name for name in tools if "delete" in name or "remove" in name]
    assert set(sg.GRANT_WRITE_TOOLS) == set(sg.GRANTS) == set(sg.GRANT_TOOLSETS)


def test_an_unknown_stored_grant_is_read_only(board):
    goal = _goal(board)
    board.set_pursuit_grant(goal["id"], "everything")

    assert sg.grant_of(board.get_goal(goal["id"])) == "readonly"
    assert sg.set_grant(goal["id"], "everything", store=board)[0] is None


def test_the_executor_takes_a_goal_missions_write_tools_into_its_grant():
    from navig.contracts.mission import Mission
    from navig.missions.executor import MissionExecutor

    tools = MissionExecutor._write_tools_for
    assert tools(Mission(title="x", capability="goal")) == frozenset()
    assert tools(Mission(title="x", capability="goal", metadata={"write_tools": ["task_add"]})) == {"task_add"}
    assert tools(Mission(title="x", capability="goal", metadata={"write_tools": "task_add"})) == frozenset()
    # Another capability cannot be handed write tools through metadata, and keeps its tools.
    assert tools(Mission(title="x", capability="remediate", metadata={"write_tools": ["task_add"]})) is None


def test_cli_grant_shows_and_changes_the_grant(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    goal = _goal(board)
    run = CliRunner().invoke

    shown = run(cli.goal_app, ["grant", goal["id"]])
    assert shown.exit_code == 0 and "readonly" in shown.output
    changed = run(cli.goal_app, ["grant", goal["id"], "workspace"])
    assert changed.exit_code == 0 and "notes" in changed.output
    assert board.get_goal(goal["id"])["grant_scope"] == "workspace"
    assert run(cli.goal_app, ["grant", goal["id"], "root"]).exit_code == 1
    assert board.get_goal(goal["id"])["grant_scope"] == "workspace"


# ── waiting on the operator: reminders, not silence ─────────────────────────


async def test_a_waiting_goal_reminds_each_scheduled_time_and_spends_nothing(tmp_path, board, calls):
    goal = _goal(board)
    sg.schedule(goal)
    ex = FakeExecutor(tmp_path, [("ok", "**Needs you**\n- create the ANTS account\nSTATUS: BLOCKED")] * 2)
    for _ in range(2):
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert sg.find_job(goal["id"]) is not None  # still scheduled

    outcome = await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert outcome.startswith("reminded") and len(ex.missions) == 2  # no third mission
    assert after["cycles_run"] == 2 and after["run_state"] == "paused"
    reminder = calls["digest"][-1]
    assert "create the ANTS account" in reminder["body"] and "no cycle was spent" in reminder["body"]
    assert "tidy" not in reminder["data"], "a repeated reminder leaves the chat the next day"
    assert any("Resume" in b["text"] for row in reminder["keyboard"] for b in row)


async def test_pausing_a_waiting_goal_stops_its_reminders(tmp_path, board, calls):
    goal = _goal(board)
    sg.schedule(goal)
    ex = FakeExecutor(tmp_path, [("ok", "**Needs you**\n- sign in\nSTATUS: BLOCKED")] * 2)
    for _ in range(2):
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    silenced, why = sg.pause_goal(goal["id"], store=board)

    assert why == "" and silenced["run_state"] == "paused"
    assert sg.find_job(goal["id"]) is None
    assert sg.pause_goal(goal["id"], store=board) == (None, "goal is already paused")
    resumed, _ = sg.resume_goal(goal["id"], store=board)
    assert resumed["run_state"] == "active" and sg.find_job(goal["id"]) is not None


async def test_a_failed_or_finished_cycle_still_drops_the_schedule(tmp_path, board, calls):
    done = _goal(board, title="done")
    sg.schedule(done)
    ex = FakeExecutor(tmp_path, [("ok", "**Found**\n- met\nSTATUS: DONE")])
    await sg.run_goal_cycle(None, done["id"], store=board, executor=ex)
    assert board.get_goal(done["id"])["run_state"] == "done" and sg.find_job(done["id"]) is None


# ── edit ─────────────────────────────────────────────────────────────────────


def test_edit_changes_the_objective_and_keeps_the_history(board, calls):
    goal = _goal(board, objective="find events in Paris")
    board.finish_pursuit_cycle(
        goal["id"], succeeded=True, report="r1", receipt_id=None, run_state="active",
        finished_at="2026-12-01T00:00:00Z",
    )

    edited, why = sg.edit_goal(goal["id"], objective="find events in Montpellier", store=board)

    assert why == ""
    assert edited["objective"] == "find events in Montpellier"
    assert edited["description"] == "find events in Montpellier"
    assert edited["cycles_run"] == 1 and edited["last_report"] == "r1"
    assert "Montpellier" in sg.build_prompt(edited, 2)


def test_edit_reschedules_only_a_goal_that_has_a_schedule(board, calls):
    active = _goal(board, title="a")
    sg.schedule(active)
    edited, _ = sg.edit_goal(active["id"], every="every 1 days", store=board)
    assert edited["every"] == "every 1 days" and edited["next_run"]
    assert calls["schedule"].count(active["id"]) == 2

    paused = _goal(board, title="p")
    sg.pause_goal(paused["id"], store=board)  # active → paused, no job
    edited, _ = sg.edit_goal(paused["id"], every="every 2 days", store=board)
    assert edited["every"] == "every 2 days" and paused["id"] not in calls["schedule"]


def test_edit_refuses_what_it_must_not_change(board, calls):
    goal = _goal(board)
    board.finish_pursuit_cycle(
        goal["id"], succeeded=True, report="r", receipt_id=None, run_state="active",
        finished_at="2026-12-01T00:00:00Z",
    )
    assert sg.edit_goal(goal["id"], store=board) == (None, "nothing to change")
    assert sg.edit_goal(goal["id"], objective="  ", store=board)[0] is None
    assert sg.edit_goal(goal["id"], every="whenever", store=board)[0] is None
    assert sg.edit_goal(goal["id"], max_cycles=0, store=board)[0] is None
    assert sg.edit_goal("nope", title="x", store=board) == (None, "no such standing goal")
    # The store's own edit can never touch the engine's record or the grant.
    board.update_pursuit(goal["id"], {"cycles_run": 0, "grant_scope": "workspace", "run_state": "done"})
    after = board.get_goal(goal["id"])
    assert after["cycles_run"] == 1 and after["grant_scope"] == "readonly" and after["run_state"] == "active"


def test_cli_edit(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    goal = _goal(board)
    sg.schedule(goal)
    run = CliRunner().invoke

    out = run(cli.goal_app, ["edit", goal["id"][:6], "--objective", "new aim", "--every", "1d", "--json"])
    assert out.exit_code == 0, out.output
    data = json.loads(out.output)
    assert data["objective"] == "new aim" and data["every"] == "every 1 days" and data["next_run"]
    assert run(cli.goal_app, ["edit", goal["id"]]).exit_code == 1  # nothing to change


async def test_a_waiting_goal_shows_when_it_reminds_next_not_that_it_has_no_next_time(
    tmp_path, board, calls, monkeypatch
):
    """`goal show` said "Next cycle: none while paused" for a goal that reminds every week."""
    from typer.testing import CliRunner

    from navig.commands import goal as cli
    from navig.telegram import goal_cards

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setenv("COLUMNS", "220")
    goal = _goal(board)
    sg.schedule(goal)
    ex = FakeExecutor(tmp_path, [("ok", "**Needs you**\n- sign the form\nSTATUS: BLOCKED")] * 2)
    for _ in range(2):  # one open question does not pause a goal; two cycles stuck on it do
        await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert board.get_goal(goal["id"])["run_state"] == "paused"
    monkeypatch.setattr(sg, "find_job", lambda gid: {"id": "job_1", "next_run": "2026-12-19T10:00:00"})
    run = CliRunner().invoke

    shown = run(cli.goal_app, ["show", goal["id"]]).output
    assert "Next reminder" in shown and "2026-12-19T10:00:00" in shown and "Waiting on you" in shown
    assert "none while paused" not in shown
    listed = run(cli.goal_app, ["list"]).output
    assert "reminds 2026-12-19 10:00" in listed
    as_json = json.loads(run(cli.goal_app, ["show", goal["id"], "--json"]).output)
    assert as_json["reminds"] is True and as_json["next_run"] == "2026-12-19T10:00:00"

    meta = goal_cards._meta(goal, cycle=1, state="paused", next_run="2026-12-19T10:00:00")
    assert "reminds you Sat 19 Dec 10:00" in meta
    assert "reminds" not in goal_cards._meta(goal, cycle=1, state="paused"), "a goal you paused yourself is silent"


def test_a_goal_the_operator_paused_still_says_it_has_no_next_time(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setenv("COLUMNS", "220")
    goal = _goal(board)
    sg.schedule(goal)
    sg.pause_goal(goal["id"], store=board)

    shown = CliRunner().invoke(cli.goal_app, ["show", goal["id"]]).output

    assert "none while paused" in shown and "Next reminder" not in shown


def test_goal_list_keeps_the_id_and_name_in_a_narrow_terminal(board, calls, monkeypatch):
    """At 80 columns (SSH) every column used to shrink: a cut id, and no goal name."""
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    run = CliRunner().invoke
    title = "Keep the backups fresh and verified every week"
    gid = json.loads(run(cli.goal_app, ["add", title, "--every", "6h", "--json"]).output)["id"]

    # The shared console reads COLUMNS once (tests/conftest.py), so set its width —
    # and put it back by assignment. `monkeypatch.setattr` on this lazy proxy decides
    # at setup whether to restore or DELETE, and which one depends on test order: the
    # delete path raised "property 'width' … has no deleter" in a mixed gate run.
    console = cli.ch.console
    before = console.width
    try:
        console.width = 80
        narrow = run(cli.goal_app, ["list"]).output
        assert gid in narrow, narrow
        assert "Keep the backups" in narrow and "active" in narrow
        assert "Every" not in narrow and "Last run" not in narrow
        assert "…" not in narrow, narrow

        console.width = 140
        wide = run(cli.goal_app, ["list"]).output
        assert gid in wide and "Every" in wide and "Last run" in wide
    finally:
        console.width = before


PREAMBLE = "Good, company space exists. Let me check for revenue/product information there:"


@pytest.mark.asyncio
async def test_a_cycle_that_stops_on_a_lead_in_is_a_failed_cycle(board, calls, tmp_path):
    """No STATUS line and no heading: the model stopped mid-work, it did not report."""
    goal = _goal(board)
    ex = FakeExecutor(
        tmp_path,
        [("ok", "**Found**\n- Disk at 41%.\nSTATUS: CONTINUE"), ("ok", PREAMBLE)],
    )

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    after = board.get_goal(goal["id"])
    assert "Disk at 41%." in after["last_report"], "the last real report is still the memory"
    assert "stopped mid-work" in after["last_error"] and "Let me check" in after["last_error"]
    assert after["fail_streak"] == 1 and after["run_state"] == "active"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("**Found**\n- nothing new", True),
        ("## Needs you\n- pick a route", True),
        ("Checked:\n- the wiki", True),
        ("All good.\nSTATUS: DONE", True),
        ("**Found** revenue snapshot 2026-12-06.", True),
        (PREAMBLE, False),
        ("I found nothing, checked everything and changed my mind.", False),
        ("", False),
    ],
)
def test_is_report(text, expected):
    assert sg.is_report(text) is expected


def test_a_stored_lead_in_is_not_fed_back_as_memory_or_shown_as_a_report(board, calls, monkeypatch):
    """The brain holds one from 2026-12-06; nothing should read it as what was found."""
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    goal = _goal(board)
    board._write("UPDATE board_goal SET last_report = ? WHERE id = ?", (PREAMBLE, goal["id"]))
    stored = board.get_goal(goal["id"])
    assert stored["last_report"] == PREAMBLE

    prompt = sg.build_prompt(stored, 2)
    assert "Let me check" not in prompt and "No cycle has produced a report yet." in prompt

    monkeypatch.setattr(cli, "_store", lambda: board)
    shown = CliRunner().invoke(cli.goal_app, ["show", goal["id"]]).output
    assert "Let me check" not in shown and "No cycle has produced a report yet." in shown

    kept = {**stored, "last_report": "Disk at 41%, the trend is flat."}
    assert "Disk at 41%" in sg.build_prompt(kept, 2), "a report without headings is still memory"


# ── the sentence a model writes on its way to the report ─────────────────────

_LED = (
    "Теперь проверю текущее время и обновлю статус цикла:\n\n"
    "**Needs you**\n- Выбрать маршрут\n\n**Found**\n- Задача просрочена\n\nSTATUS: BLOCKED"
)


def test_a_lead_in_before_the_first_heading_is_not_part_of_the_report():
    verdict, report = sg.parse_verdict(_LED)

    assert verdict == "blocked"
    assert report.startswith("**Needs you**") and "Теперь проверю" not in report
    assert "Задача просрочена" in report


@pytest.mark.parametrize(
    "report",
    [
        "This week the dossier moved forward.\n\n**Found**\n- NEPH issued",  # a sentence, not an announcement
        "**Found**\n- Checked the following:\n- one",  # nothing before the first heading
        "Let me check the revenue there:",  # no heading: refused elsewhere, never emptied here
        ("Background. " * 60) + "see below:\n\n**Found**\n- x",  # long: content, not a lead-in
    ],
)
def test_only_a_short_announcing_lead_in_is_cut(report):
    assert sg.strip_lead_in(report) == report.strip()


@pytest.mark.parametrize(
    "lead",
    [
        "---\n\n",  # live 2026-12-13: a goal card opened on a bare rule
        "***\n",
        "Now updating the cycle status:\n\n---\n\n",  # the rule hid the announcing ":"
    ],
)
def test_a_rule_before_the_first_heading_is_layout_not_content(lead):
    assert sg.strip_lead_in(lead + "**Needs you**\n- pick one") == "**Needs you**\n- pick one"


def test_a_rule_does_not_make_a_real_introduction_disposable():
    report = "This week the dossier moved forward.\n\n---\n\n**Found**\n- NEPH issued"
    assert sg.strip_lead_in(report) == report


def test_a_stored_report_with_a_lead_in_is_not_handed_to_the_next_cycle(board):
    goal = _goal(board)
    goal["last_report"] = "Now updating the cycle status:\n\n**Found**\n- disk at 71%"

    prompt = sg.build_prompt(goal, 2)

    assert "disk at 71%" in prompt and "Now updating the cycle status" not in prompt


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (_LED.replace("\n\nSTATUS: BLOCKED", ""), "Needs you: Выбрать маршрут"),
        ("**Found** nothing new", "Found: nothing new"),
        ("## Checked\n\n* the task list", "Checked: the task list"),
        ("Nothing new this week.", "Nothing new this week."),
        ("**Found**", "Found"),
        ("", ""),
    ],
)
def test_a_cycle_summary_says_what_was_reported_not_which_heading_came_first(report, expected):
    assert sg.summary_line(report) == expected


def test_cli_history_summarises_a_cycle_by_its_content(tmp_path, board, calls, monkeypatch):
    import asyncio

    from typer.testing import CliRunner

    from navig.commands import goal as cli

    goal = _goal(board)
    ex = FakeExecutor(tmp_path, [("ok", _LED)])
    asyncio.run(sg.run_goal_cycle(None, goal["id"], store=board, executor=ex))
    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(sg, "history", lambda gid, **kw: [
        {"cycle": 1, "status": "succeeded", "verdict": "blocked", "started_at": "2026-12-19T09:00:00",
         "receipt_id": "0ea6c035", "report": board.get_goal(goal["id"])["last_report"], "error": None},
    ])
    monkeypatch.setenv("COLUMNS", "200")

    out = CliRunner().invoke(cli.goal_app, ["history", goal["id"]]).output

    assert "Needs you: Выбрать маршрут" in out and "Теперь проверю" not in out


def test_cli_resume_rolls_back_when_scheduling_fails(board, calls, monkeypatch):
    """A failed schedule on resume must leave the goal paused (retryable), not an
    'active' goal with no job that resume then refuses to repair."""
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    run = CliRunner().invoke
    gid = json.loads(run(cli.goal_app, ["add", "Keep backups fresh", "--json"]).output)["id"]
    assert run(cli.goal_app, ["pause", gid]).exit_code == 0

    def broken_schedule(goal):
        raise OSError("scheduler store locked")

    monkeypatch.setattr(sg, "schedule", broken_schedule)
    result = run(cli.goal_app, ["resume", gid])

    assert result.exit_code == 1
    assert board.get_goal(gid)["run_state"] == "paused"


def test_the_overview_gives_screens_an_offset_aware_next_run(board, monkeypatch):
    """A desktop in another timezone must not read this host's wall clock as its own."""
    goal = _goal(board)
    monkeypatch.setattr(sg, "next_run_of", lambda gid: "2026-12-19T10:00:00")
    shown = datetime.fromisoformat(sg.overview(goal)["next_run"])
    assert shown.utcoffset() is not None
    assert shown == datetime(2026, 12, 19, 10, 0).astimezone()


# ── a goal that may write works on alone ────────────────────────────────────


async def test_a_goal_that_may_write_keeps_going_when_it_has_a_question(tmp_path, board, calls):
    goal = _goal(board, grant_scope="workspace")
    sg.schedule(goal)
    report = "**Needs you**\n- **Buy the domain?** It costs 12 euros.\n**Changed**\n- Decided: income first.\n"
    ex = FakeExecutor(tmp_path, [("ok", report + "STATUS: BLOCKED"), ("ok", "**Found**\n- x\nSTATUS: CONTINUE")])

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert board.get_goal(goal["id"])["run_state"] == "active"
    card = calls["digest"][0]["card"].classic_html()
    assert card.index("Decided: income first.") < card.index("Buy the domain?")
    assert "carrying on by myself" in card and "tidy" not in calls["digest"][0]["data"]

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert len(ex.missions) == 2, "the next cycle runs without an answer"


async def test_a_goal_stuck_on_an_old_question_carries_on_and_one_you_paused_does_not(tmp_path, board, calls):
    goal = _goal(board, grant_scope="workspace")
    sg.schedule(goal)
    board.set_pursuit_state(goal["id"], "paused")  # as a BLOCKED cycle used to leave it
    ex = FakeExecutor(tmp_path, [("ok", "**Found**\n- x\nSTATUS: CONTINUE")] * 2)

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert board.get_goal(goal["id"])["run_state"] == "active" and len(ex.missions) == 1

    sg.pause_goal(goal["id"], store=board)
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)
    assert board.get_goal(goal["id"])["run_state"] == "paused" and len(ex.missions) == 1


def test_only_a_goal_that_may_write_is_told_to_decide_alone():
    alone = sg.build_prompt({"title": "t", "max_cycles": 3, "grant_scope": "workspace"}, 1)
    assert "You run on your own" in alone and "spend money" in alone and "BLOCKED" not in alone
    assert "You run on your own" not in sg.build_prompt({"title": "t", "max_cycles": 3}, 1)
