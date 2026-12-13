"""Mission ownership, failover and recovery — deterministic, no network, no real host.

Each test names the failure it reproduces. Before the fix:

* a claim was a compare-and-set on ONE process's memory, and ``flush()`` wrote that
  memory over ``missions.json`` wholesale — two processes on the Brain (the gateway and
  ``navig missions work``) could both win the same mission, and a stale flush rolled a
  claimed mission back to ``queued`` (duplicate dispatch);
* a mission addressed to a node was handed to the Brain's own agent executor by
  ``POST /runtime/missions`` and by the recovery sweep (wrong machine, raced the node);
* a mission RUNNING when the Brain died stayed RUNNING for ever, with no receipt;
* a completion carried no claim identity — a node whose claim had been timed out and
  retried overwrote the attempt that owned the mission, and a retried completion whose
  first answer was lost was refused with 422 after it had landed;
* the executor started missions without consulting the Brain fence.

Time is injected (``now=``); processes are separate ``RuntimeStore`` instances on one
directory, plus one real multi-process race.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from navig.contracts.mission import Mission, MissionStatus
from navig.contracts.store import (
    CLAIM_GRACE_SECS,
    RuntimeStore,
    StaleClaim,
)
from navig.missions.claimer import (
    ClaimLost,
    HttpTransport,
    MissionClaimer,
    StoreTransport,
)
from navig.missions.executor import MissionExecutor
from navig.missions.scheduler import MissionScheduler

T0 = 1_800_000_000.0


def _queued(store: RuntimeStore, mid: str, *, node_id: str | None = "node-a", timeout: float = 60):
    mission = Mission(title=mid, mission_id=mid, node_id=node_id, timeout_secs=timeout)
    store.create_mission(mission)
    store.flush()
    return mission


def _fresh(tmp_path) -> RuntimeStore:
    """A new process opening the same store."""
    return RuntimeStore(store_dir=tmp_path)


# ── duplicate dispatch ───────────────────────────────────────────────────────


def test_two_processes_cannot_both_claim_one_mission(tmp_path):
    seed = _fresh(tmp_path)
    _queued(seed, "m1")
    gateway, worker = _fresh(tmp_path), _fresh(tmp_path)  # both loaded it QUEUED

    worker.claim_mission("m1", claimant="node-a", token="t-worker")
    with pytest.raises(ValueError):
        gateway.claim_mission("m1", claimant="node-b", token="t-gateway")

    assert _fresh(tmp_path).get_mission("m1").claim["claimant"] == "node-a"


def test_a_stale_flush_does_not_roll_a_claim_back_to_queued(tmp_path):
    seed = _fresh(tmp_path)
    _queued(seed, "m1")
    gateway = _fresh(tmp_path)  # holds m1 QUEUED in memory
    _fresh(tmp_path).claim_mission("m1", claimant="node-a", token="t1")

    gateway.flush()  # before: wrote its QUEUED copy over the claim

    on_disk = _fresh(tmp_path).get_mission("m1")
    assert on_disk.status == MissionStatus.RUNNING
    assert on_disk.claim["token"] == "t1"
    assert gateway.get_mission("m1").status == MissionStatus.RUNNING, "adopted in place"


def test_a_flush_keeps_missions_another_process_created(tmp_path):
    gateway = _fresh(tmp_path)
    gateway.flush()
    _queued(_fresh(tmp_path), "from-mcp")  # e.g. the MCP runtime tool, another process

    gateway.flush()

    assert _fresh(tmp_path).get_mission("from-mcp") is not None


@pytest.mark.skipif(sys.platform == "win32", reason="fork-free spawn is slow on Windows")
def test_a_real_multi_process_race_has_exactly_one_winner(tmp_path):
    _queued(_fresh(tmp_path), "race")
    script = textwrap.dedent(
        f"""
        import sys
        from navig.contracts.store import RuntimeStore
        store = RuntimeStore(store_dir={str(tmp_path)!r})
        try:
            store.claim_mission("race", claimant=sys.argv[1], token=sys.argv[1])
            print("won")
        except ValueError:
            print("lost")
        """
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, f"node-{i}"], stdout=subprocess.PIPE, text=True
        )
        for i in range(4)
    ]
    answers = [p.communicate(timeout=120)[0].strip() for p in procs]

    assert answers.count("won") == 1, answers
    assert answers.count("lost") == 3, answers


def test_a_retried_claim_with_the_same_token_is_still_ours(tmp_path):
    """Lost acknowledgment on the claim: the server applied it, the answer never arrived."""
    store = _fresh(tmp_path)
    _queued(store, "m1")
    store.claim_mission("m1", claimant="node-a", token="t1")

    again = _fresh(tmp_path).claim_mission("m1", claimant="node-a", token="t1")

    assert again.status == MissionStatus.RUNNING
    with pytest.raises(ValueError):  # a DIFFERENT token is somebody else
        _fresh(tmp_path).claim_mission("m1", claimant="node-b", token="t2")


# ── local-only vs remote execution ───────────────────────────────────────────


async def test_the_executor_leaves_a_node_addressed_mission_for_its_claimer(tmp_path):
    ex = MissionExecutor(gateway=SimpleNamespace(), store=_fresh(tmp_path))
    ran: list[str] = []
    ex._execute = lambda m: ran.append(m.mission_id)  # type: ignore[method-assign]

    mission = Mission(title="probe", mission_id="for-node", node_id="neuron")
    await ex.submit(mission)

    assert ran == []
    assert mission.mission_id not in ex.active
    assert _fresh(tmp_path).get_mission("for-node").status == MissionStatus.QUEUED


async def test_the_recovery_sweep_does_not_drive_a_node_mission(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "for-node", node_id="neuron")
    _queued(store, "brain-own", node_id=None)
    submitted: list[str] = []

    async def submit(m):
        submitted.append(m.mission_id)

    executor = SimpleNamespace(store=store, active=set(), submit=submit)
    await MissionScheduler(SimpleNamespace(), executor)._sweep()

    assert submitted == ["brain-own"]


# ── unexpected Brain termination / restart during execution ─────────────────


def test_a_mission_running_when_the_brain_died_is_closed_at_boot_not_rerun(tmp_path):
    dying = _fresh(tmp_path)
    mission = _queued(dying, "m1", node_id=None)
    mission.start()  # the executor's own start: no claim
    dying.flush()
    del dying  # the process is gone

    rebooted = _fresh(tmp_path)
    assert rebooted.recover_interrupted(boot=False, now=T0) == [], "not at a periodic sweep"
    closed = rebooted.recover_interrupted(boot=True, now=T0)

    assert [m.mission_id for m in closed] == ["m1"]
    after = _fresh(tmp_path).get_mission("m1")
    assert after.status == MissionStatus.FAILED
    assert "interrupted" in after.error
    assert len(_fresh(tmp_path).list_receipts(mission_id="m1")) == 1
    after.retry()  # the operator's explicit choice is still available
    assert after.status == MissionStatus.QUEUED


def test_boot_recovery_spares_what_this_process_is_running(tmp_path):
    store = _fresh(tmp_path)
    mission = _queued(store, "live", node_id=None)
    mission.start()
    store.flush()

    assert store.recover_interrupted(active={"live"}, boot=True, now=T0) == []
    assert store.get_mission("live").status == MissionStatus.RUNNING


async def test_the_scheduler_recovers_at_boot_through_the_real_store(tmp_path):
    store = _fresh(tmp_path)
    mission = _queued(store, "m1", node_id=None)
    mission.start()
    store.flush()

    async def submit(_m):  # pragma: no cover - nothing queued
        raise AssertionError("nothing should be submitted")

    executor = SimpleNamespace(store=_fresh(tmp_path), active=set(), submit=submit)
    closed = await MissionScheduler(SimpleNamespace(), executor).recover_interrupted(boot=True)

    assert [m.mission_id for m in closed] == ["m1"]


# ── expired ownership / executor disconnect and reconnect ───────────────────


def test_a_live_claim_is_left_alone_and_an_expired_one_is_timed_out(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    store.claim_mission("m1", claimant="node-a", token="t1", now=T0)

    deadline = T0 + 60 + CLAIM_GRACE_SECS
    assert store.recover_interrupted(now=deadline) == []
    closed = _fresh(tmp_path).recover_interrupted(now=deadline + 1)

    assert [m.status for m in closed] == [MissionStatus.TIMED_OUT]
    assert "node-a" in closed[0].error


def test_a_node_that_reconnects_after_its_claim_was_retried_cannot_overwrite(tmp_path):
    brain = _fresh(tmp_path)
    _queued(brain, "m1", timeout=60)
    node_a = _fresh(tmp_path)
    node_a.claim_mission("m1", claimant="node-a", token="t-a", now=T0)
    # node-a disconnects; the brain times the claim out and retries the mission
    brain.recover_interrupted(now=T0 + 10_000)
    brain.advance_mission("m1", "retry")
    brain.flush()
    _fresh(tmp_path).claim_mission("m1", claimant="node-b", token="t-b", now=T0 + 10_001)

    # node-a comes back and reports its (old) result
    with pytest.raises(StaleClaim):
        node_a.complete_mission("m1", succeeded=True, result="old", claim_token="t-a")

    current = _fresh(tmp_path).get_mission("m1")
    assert current.status == MissionStatus.RUNNING
    assert current.claim["claimant"] == "node-b"
    _fresh(tmp_path).complete_mission("m1", succeeded=True, result="new", claim_token="t-b")
    done = _fresh(tmp_path)
    assert done.get_mission("m1").result == "new"
    succeeded = [r for r in done.list_receipts(mission_id="m1") if r.outcome.value == "succeeded"]
    assert len(succeeded) == 1


def test_a_late_result_after_the_brain_gave_up_is_refused(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    store.claim_mission("m1", claimant="node-a", token="t1", now=T0)
    _fresh(tmp_path).recover_interrupted(now=T0 + 10_000)

    with pytest.raises(StaleClaim):
        store.complete_mission("m1", succeeded=True, result="late", claim_token="t1")
    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.TIMED_OUT


async def test_the_claimer_reports_a_lost_claim_instead_of_crashing(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)

    def execute(_mission):
        # while the node works, the brain gives up on it and somebody else takes over
        brain = _fresh(tmp_path)
        brain.recover_interrupted(now=10**12)
        return {"done": True}

    outcome = await MissionClaimer(StoreTransport(store, node_id="node-a"), node_id="node-a",
                                   execute=execute).run_once()

    assert outcome.claimed and not outcome.succeeded
    assert "claim lost" in outcome.error
    assert outcome.receipt_id == ""


# ── stale / duplicate acknowledgments ────────────────────────────────────────


def test_a_retried_completion_replays_the_first_receipt(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1")
    store.claim_mission("m1", claimant="node-a", token="t1")
    first = store.complete_mission("m1", succeeded=True, result={"a": 1}, claim_token="t1")
    store.flush()

    again = _fresh(tmp_path).complete_mission("m1", succeeded=True, result={"a": 1}, claim_token="t1")

    assert again.receipt_id == first.receipt_id
    assert len(_fresh(tmp_path).list_receipts(mission_id="m1")) == 1


async def test_http_claim_and_completion_retry_with_the_same_token():
    import aiohttp

    calls: list[dict] = []
    failures = {"left": 2}

    class _Response:
        def __init__(self, status, body):
            self.status, self._body = status, body

        async def text(self, **_k):
            return self._body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_e):
            return False

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_e):
            return False

        def request(self, method, url, json=None, headers=None):
            calls.append({"url": url, "json": json})
            if failures["left"] and len(calls) % 2 == 1:
                failures["left"] -= 1
                raise aiohttp.ServerDisconnectedError()  # the answer was lost in transit
            if url.endswith("/complete"):
                return _Response(201, '{"data": {"receipt_id": "r-1"}}')
            return _Response(200, "{}")

    transport = HttpTransport("http://brain", "k", node_id="node-a",
                              session_factory=lambda **_k: _Session())
    assert await transport.claim("m1") is True
    assert await transport.complete("m1", succeeded=True, result=1) == "r-1"

    claims = [c["json"]["claim_token"] for c in calls if c["url"].endswith("/advance")]
    completes = [c["json"]["claim_token"] for c in calls if c["url"].endswith("/complete")]
    assert len(claims) == 2 and len(set(claims)) == 1
    assert len(completes) == 2 and completes[0] == claims[0] == completes[1]


async def test_http_stale_completion_is_a_lost_claim():
    class _Response:
        status = 409

        async def text(self, **_k):
            return '{"error": "stale_claim"}'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_e):
            return False

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_e):
            return False

        def request(self, *_a, **_k):
            return _Response()

    transport = HttpTransport("http://brain", "k", session_factory=lambda **_k: _Session())
    with pytest.raises(ClaimLost):
        await transport.complete("m1", succeeded=True)


async def test_the_routes_claim_on_disk_and_refuse_a_stale_completion(tmp_path, monkeypatch):
    pytest.importorskip("aiohttp")
    from unittest.mock import AsyncMock, MagicMock

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.routes import runtime

    monkeypatch.setattr(runtime, "require_bearer_auth", lambda *_a, **_k: None)
    store = _fresh(tmp_path)
    monkeypatch.setattr("navig.contracts.store.get_runtime_store", lambda: store)
    gw = MagicMock()
    gw.policy_check = AsyncMock(return_value=None)
    gw.mission_executor.submit = AsyncMock()  # must NOT be used for a node mission
    app = web.Application()
    runtime.register(app, gw)

    async with TestClient(TestServer(app)) as client:
        created = await client.post(
            "/runtime/missions", json={"title": "p", "mission_id": "m1", "node_id": "neuron"}
        )
        assert created.status == 201
        gw.mission_executor.submit.assert_not_awaited()

        # another process on the brain claims it first, directly in the store
        _fresh(tmp_path).claim_mission("m1", claimant="local-worker", token="t-local")

        lost = await client.post(
            "/runtime/missions/m1/advance",
            json={"action": "start", "claim_token": "t-n", "claimant": "neuron"},
        )
        assert lost.status == 422  # not queued any more: the node did not win it

        stale = await client.post(
            "/runtime/missions/m1/complete", json={"outcome": "success", "claim_token": "t-n"}
        )
        assert stale.status == 409
        assert "stale_claim" in json.dumps(await stale.json())
    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.RUNNING


# ── two competing authorities: the executor is fenced ───────────────────────


@pytest.mark.parametrize("fence", ["stale", "unknown"])
async def test_a_fenced_out_brain_does_not_start_a_mission(tmp_path, monkeypatch, fence):
    from navig.brain import guard

    monkeypatch.setattr(guard, "fence_state", lambda **_k: fence)
    ex = MissionExecutor(gateway=SimpleNamespace(), store=_fresh(tmp_path))
    ran: list[str] = []

    async def run_draft(m):
        ran.append(m.mission_id)
        return "done"

    ex._run_draft = run_draft  # type: ignore[method-assign]
    mission = Mission(title="t", metadata={"autonomy": "draft"})
    ex.store.create_mission(mission)

    result = await ex._execute(mission)

    assert ran == []
    assert result.status == MissionStatus.CANCELLED
    assert "Brain" in result.error or "ownership" in result.error
    assert len(ex.store.list_receipts(mission_id=mission.mission_id)) == 1


async def test_the_owning_brain_still_runs_it(tmp_path, monkeypatch):
    from navig.brain import guard

    monkeypatch.setattr(guard, "fence_state", lambda **_k: guard.FENCE_OK)
    ex = MissionExecutor(gateway=SimpleNamespace(), store=_fresh(tmp_path))

    async def run_draft(_m):
        return "done"

    ex._run_draft = run_draft  # type: ignore[method-assign]
    mission = Mission(title="t", metadata={"autonomy": "draft"})
    ex.store.create_mission(mission)

    assert (await ex._execute(mission)).status == MissionStatus.SUCCEEDED


async def test_a_fenced_out_brain_does_not_rewrite_the_record_on_recovery(tmp_path, monkeypatch):
    from navig.brain import guard

    monkeypatch.setattr(guard, "fence_state", lambda **_k: guard.FENCE_STALE)
    store = _fresh(tmp_path)
    mission = _queued(store, "m1", node_id=None)
    mission.start()
    store.flush()
    executor = SimpleNamespace(store=store, active=set())

    closed = await MissionScheduler(SimpleNamespace(), executor).recover_interrupted(boot=True)

    assert closed == []
    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.RUNNING


def test_an_unreadable_store_refuses_the_claim(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1")
    (tmp_path / "missions.json").write_text("{not json", encoding="utf-8")

    with pytest.raises(OSError):
        store.claim_mission("m1", claimant="node-a")
    # and the unreadable file was not overwritten
    assert (tmp_path / "missions.json").read_text(encoding="utf-8") == "{not json"


def test_rows_from_an_older_version_still_load_and_merge(tmp_path):
    legacy = {"title": "old", "mission_id": "m-old", "status": "queued", "metadata": {}}
    (tmp_path / "missions.json").write_text(json.dumps([legacy]), encoding="utf-8")

    store = _fresh(tmp_path)
    assert store.get_mission("m-old").revision == 0
    store.claim_mission("m-old", claimant="node-a")
    assert _fresh(tmp_path).get_mission("m-old").status == MissionStatus.RUNNING



# ── losing the Brain while running: the gateway stands down ─────────────────


async def test_the_heartbeat_reports_a_proven_takeover_and_only_that():
    from navig.brain import heartbeat
    from navig.brain.lease import StaleEpoch

    lost: list[str] = []

    async def on_lost(reason):
        lost.append(reason)

    def stale():
        raise StaleEpoch("epoch 7 is stale")

    await heartbeat.heartbeat_loop(interval=0.001, refresh=stale, on_lost=on_lost)
    assert lost == ["epoch 7 is stale"]

    def unreachable():
        raise ConnectionError("authority down")

    lost.clear()
    await heartbeat.heartbeat_loop(
        interval=0.001, refresh=unreachable, max_failures=2, on_lost=on_lost
    )
    assert lost == [], "an outage is not a takeover"


async def test_the_gateway_stands_down_telegram_and_the_scheduler_once(monkeypatch):
    from navig.core import incidents
    from navig.gateway.server import NavigGateway

    recorded: list[tuple] = []
    monkeypatch.setattr(incidents, "record", lambda event, **data: recorded.append((event, data)))

    class _Stoppable:
        def __init__(self):
            self.stops = 0
            self.kwargs: dict = {}

        async def stop(self, **kwargs):
            self.stops += 1
            self.kwargs = kwargs

    telegram, scheduler = _Stoppable(), _Stoppable()
    gw = SimpleNamespace(channels={"telegram": telegram, "web": object()},
                         mission_scheduler=scheduler)

    await NavigGateway._on_brain_ownership_lost(gw, "epoch 7 is stale")
    await NavigGateway._on_brain_ownership_lost(gw, "again")

    assert telegram.stops == 1 and scheduler.stops == 1
    # the bot's webhook now belongs to the new Brain: a local-only stop
    assert telegram.kwargs == {"release_webhook": False}
    assert "telegram" not in gw.channels and "web" in gw.channels
    assert gw.brain_ownership_lost == "epoch 7 is stale"
    assert [event for event, _ in recorded] == [incidents.BRAIN_OWNERSHIP_REFUSED]


async def test_recovery_only_mode_closes_interrupted_work_but_drives_nothing(tmp_path):
    store = _fresh(tmp_path)
    crashed = _queued(store, "crashed", node_id=None)
    crashed.start()
    _queued(store, "waiting", node_id=None)
    store.flush()
    submitted: list[str] = []

    async def submit(m):
        submitted.append(m.mission_id)

    scheduler = MissionScheduler(SimpleNamespace(), SimpleNamespace(
        store=_fresh(tmp_path), active=set(), submit=submit))
    await scheduler.start(recovery_only=True)
    await scheduler.stop()

    after = _fresh(tmp_path)
    assert after.get_mission("crashed").status == MissionStatus.FAILED
    assert after.get_mission("waiting").status == MissionStatus.QUEUED
    assert submitted == []


async def test_a_fenced_out_brain_does_not_run_a_board_card(tmp_path, monkeypatch):
    from navig.brain import guard
    from navig.missions.executor import MissionRefused

    monkeypatch.setattr(guard, "fence_state", lambda **_k: guard.FENCE_STALE)
    ex = MissionExecutor(gateway=SimpleNamespace(), store=_fresh(tmp_path))
    ran: list[int] = []

    with pytest.raises(MissionRefused):
        await ex.run_tracked(title="card", capability="board_card", fn=lambda: ran.append(1))

    assert ran == []
    [mission] = ex.store.list_missions()
    assert mission.status == MissionStatus.CANCELLED
    assert len(ex.store.list_receipts(mission_id=mission.mission_id)) == 1


async def test_the_crash_path_does_not_fail_a_mission_someone_else_claimed(tmp_path, monkeypatch):
    from navig.brain import guard

    monkeypatch.setattr(guard, "fence_state", lambda **_k: guard.FENCE_OK)
    ex = MissionExecutor(gateway=SimpleNamespace(), store=_fresh(tmp_path))
    mission = Mission(title="t", metadata={"autonomy": "draft"})
    ex.store.create_mission(mission)

    async def emit(m):
        if m.status == MissionStatus.RUNNING:
            # the flush adopted another process's claim on this row, then emit blew up
            m.metadata["claim"] = {"token": "theirs", "claimant": "node-b"}
            raise RuntimeError("sse down")

    ex._emit = emit  # type: ignore[method-assign]
    result = await ex._execute(mission)

    assert result.status == MissionStatus.RUNNING, "left for its claimant to finish"
    assert ex.store.list_receipts(mission_id=mission.mission_id) == []


async def test_a_local_only_telegram_stop_leaves_the_successors_webhook_alone():
    from navig.gateway.channels.telegram import TelegramChannel

    calls: list[str] = []

    async def api_call(method, *_a, **_k):
        calls.append(method)

    channel = TelegramChannel.__new__(TelegramChannel)
    channel.__dict__.update(
        _running=True, _notifier=None, _use_webhook=True, _poll_task=None,
        _reminder_task=None, _session=None, _last_event_at=None, _api_call=api_call,
    )

    await channel.stop(release_webhook=False)
    assert calls == []
    channel._running = True
    await channel.stop()  # an ordinary shutdown still releases what it set
    assert calls == ["deleteWebhook"]


def test_a_crash_between_writes_never_replays_the_previous_attempts_receipt(tmp_path, monkeypatch):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    store.claim_mission("m1", claimant="node-a", token="t-a", now=T0)
    store.recover_interrupted(now=T0 + 10_000)  # attempt 1 -> timed_out receipt
    store.advance_mission("m1", "retry")
    store.flush()
    _fresh(tmp_path).claim_mission("m1", claimant="node-b", token="t-b")

    crashing = _fresh(tmp_path)
    monkeypatch.setattr(crashing, "_write_receipts_locked", lambda: (_ for _ in ()).throw(
        OSError("power cut")))
    with pytest.raises(OSError):
        crashing.complete_mission("m1", succeeded=True, result="new", claim_token="t-b")

    replay = _fresh(tmp_path).complete_mission("m1", succeeded=True, result="new",
                                               claim_token="t-b")
    assert replay.outcome.value == "succeeded", "not attempt 1's timed_out receipt"
    again = _fresh(tmp_path).complete_mission("m1", succeeded=True, result="new",
                                              claim_token="t-b")
    assert again.receipt_id == replay.receipt_id


async def test_a_node_backlog_cannot_starve_the_brains_own_recovery(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "brain-orphan", node_id=None)  # oldest
    for i in range(150):  # newer, all for an offline node
        store.create_mission(Mission(title=f"n{i}", mission_id=f"n{i:03d}", node_id="offline",
                                     created_at=f"2099-01-01T00:00:{i % 60:02d}+00:00"))
    store.flush()
    submitted: list[str] = []

    async def submit(m):
        submitted.append(m.mission_id)

    executor = SimpleNamespace(store=_fresh(tmp_path), active=set(), submit=submit)
    await MissionScheduler(SimpleNamespace(), executor)._sweep()

    assert submitted == ["brain-orphan"]


async def test_boot_recovery_stays_owed_until_the_fence_can_be_confirmed(tmp_path, monkeypatch):
    from navig.brain import guard

    store = _fresh(tmp_path)
    mission = _queued(store, "m1", node_id=None)
    mission.start()
    store.flush()
    answers = iter([guard.FENCE_UNKNOWN, guard.FENCE_OK])
    monkeypatch.setattr(guard, "fence_state", lambda **_k: next(answers))
    scheduler = MissionScheduler(SimpleNamespace(), SimpleNamespace(
        store=_fresh(tmp_path), active=set()))

    assert await scheduler.recover_interrupted(boot=True) == []  # authority blip at boot
    closed = await scheduler.recover_interrupted(boot=False)  # a later periodic sweep

    assert [m.mission_id for m in closed] == ["m1"]
    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.FAILED


def test_a_crash_during_recovery_never_loses_the_receipt(tmp_path, monkeypatch):
    store = _fresh(tmp_path)
    mission = _queued(store, "m1", node_id=None)
    mission.start()
    store.flush()

    crashing = _fresh(tmp_path)
    monkeypatch.setattr(crashing, "_write_receipts_locked", lambda: (_ for _ in ()).throw(
        OSError("power cut")))
    with pytest.raises(OSError):
        crashing.recover_interrupted(boot=True, now=T0)
    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.FAILED
    assert _fresh(tmp_path).list_receipts(mission_id="m1") == []  # the gap

    assert _fresh(tmp_path).recover_interrupted(boot=True, now=T0) == []  # nothing new to close
    repaired = _fresh(tmp_path)
    [receipt] = repaired.list_receipts(mission_id="m1")
    assert receipt.outcome.value == "failed"
    assert repaired.get_mission("m1").metadata["recovery"]["receipt_id"] == receipt.receipt_id
    _fresh(tmp_path).recover_interrupted(boot=True, now=T0)
    assert len(_fresh(tmp_path).list_receipts(mission_id="m1")) == 1, "repaired once, not again"


async def test_boot_recovery_never_closes_a_mission_this_process_just_started(tmp_path, monkeypatch):
    """Recovery copies ``active``, then a request starts a mission, then recovery scans."""
    from navig.brain import guard

    monkeypatch.setattr(guard, "fence_state", lambda **_k: guard.FENCE_OK)
    ex = MissionExecutor(gateway=SimpleNamespace(), store=_fresh(tmp_path))
    snapshot = set(ex.active)  # taken BEFORE the mission exists
    started = asyncio.Event()
    finish = asyncio.Event()

    async def run_draft(_m):
        started.set()
        await finish.wait()
        return "the result"

    ex._run_draft = run_draft  # type: ignore[method-assign]
    mission = Mission(title="live", metadata={"autonomy": "draft"})
    task = asyncio.create_task(ex.run_to_completion(mission))
    await started.wait()

    closed = _fresh(tmp_path).recover_interrupted(active=snapshot, boot=True)
    finish.set()
    result = await task

    assert closed == []
    assert result.status == MissionStatus.SUCCEEDED and result.result == "the result"


def test_boot_recovery_still_closes_what_an_earlier_process_started(tmp_path):
    store = _fresh(tmp_path)
    mission = _queued(store, "m1", node_id=None)
    mission.start()
    mission.metadata["runner"] = {"process": "an-earlier-boot", "pid": 1}
    store.flush()

    closed = _fresh(tmp_path).recover_interrupted(boot=True, now=T0)

    assert [m.mission_id for m in closed] == ["m1"]


# ── long missions: the node renews its claim ─────────────────────────────────


def test_a_renewed_claim_outlives_its_first_deadline(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    store.claim_mission("m1", claimant="node-a", token="t1", now=T0)
    first_deadline = T0 + 60 + CLAIM_GRACE_SECS

    _fresh(tmp_path).renew_claim("m1", token="t1", now=first_deadline - 10)

    assert _fresh(tmp_path).recover_interrupted(now=first_deadline + 1) == []
    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.RUNNING


def test_a_stale_token_cannot_renew(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    store.claim_mission("m1", claimant="node-a", token="t1", now=T0)
    _fresh(tmp_path).recover_interrupted(now=T0 + 10_000)  # given up on

    with pytest.raises(StaleClaim):
        _fresh(tmp_path).renew_claim("m1", token="t1", now=T0 + 10_001)
    with pytest.raises(StaleClaim):
        _fresh(tmp_path).renew_claim("m1", token="someone-else")


def test_a_stale_flush_does_not_roll_a_renewal_back(tmp_path):
    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    store.claim_mission("m1", claimant="node-a", token="t1", now=T0)
    gateway = _fresh(tmp_path)  # holds the original deadline in memory
    _fresh(tmp_path).renew_claim("m1", token="t1", now=T0 + 500)

    gateway.flush()

    assert _fresh(tmp_path).get_mission("m1").claim["renewed_at"] == T0 + 500


async def test_the_claimer_renews_while_a_long_synchronous_mission_runs(tmp_path):
    import time as _time

    store = _fresh(tmp_path)
    _queued(store, "m1", timeout=60)
    transport = StoreTransport(store, node_id="node-a")
    renewals: list[str] = []
    real_renew = transport.renew

    async def counting_renew(mission_id):
        renewals.append(mission_id)
        await real_renew(mission_id)

    transport.renew = counting_renew  # type: ignore[method-assign]

    def slow(_mission):  # blocking work: must not starve the renewal loop
        _time.sleep(0.25)
        return {"done": True}

    outcome = await MissionClaimer(transport, node_id="node-a", execute=slow,
                                   renew_every=0.05).run_once()

    assert outcome.succeeded
    assert len(renewals) >= 2, renewals
    assert "renewed_at" in _fresh(tmp_path).get_mission("m1").claim


async def test_http_renew_reads_a_conflict_as_a_lost_claim():
    class _Response:
        def __init__(self, status):
            self.status = status

        async def text(self, **_k):
            return '{"error": "stale_claim"}'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_e):
            return False

    statuses = iter([200, 409])
    sent: list[dict] = []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_e):
            return False

        def request(self, method, url, json=None, headers=None):
            sent.append(json)
            return _Response(next(statuses))

    transport = HttpTransport("http://brain", "k", node_id="node-a",
                              session_factory=lambda **_k: _Session())
    assert await transport.claim("m1") is True
    with pytest.raises(ClaimLost):
        await transport.renew("m1")
    assert sent[1]["action"] == "renew" and sent[1]["claim_token"] == sent[0]["claim_token"]


async def test_the_renew_route_extends_and_refuses_a_stale_token(tmp_path, monkeypatch):
    pytest.importorskip("aiohttp")
    from unittest.mock import AsyncMock, MagicMock

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.routes import runtime

    monkeypatch.setattr(runtime, "require_bearer_auth", lambda *_a, **_k: None)
    store = _fresh(tmp_path)
    monkeypatch.setattr("navig.contracts.store.get_runtime_store", lambda: store)
    gw = MagicMock()
    gw.policy_check = AsyncMock(return_value=None)
    app = web.Application()
    runtime.register(app, gw)
    _queued(store, "m1")

    async with TestClient(TestServer(app)) as client:
        won = await client.post("/runtime/missions/m1/advance",
                                json={"action": "start", "claim_token": "t1", "claimant": "n"})
        assert won.status == 200
        renewed = await client.post("/runtime/missions/m1/advance",
                                    json={"action": "renew", "claim_token": "t1"})
        assert renewed.status == 200
        stale = await client.post("/runtime/missions/m1/advance",
                                  json={"action": "renew", "claim_token": "nope"})
        assert stale.status == 409
        missing = await client.post("/runtime/missions/m1/advance", json={"action": "renew"})
        assert missing.status == 422


def test_an_operator_cancel_from_a_stale_process_is_not_lost(tmp_path):
    """MCP holds m1 QUEUED; a node claims and renews; the operator cancels via MCP."""
    seed = _fresh(tmp_path)
    _queued(seed, "m1", timeout=60)
    mcp = _fresh(tmp_path)  # long-lived, stale copy
    node = _fresh(tmp_path)
    node.claim_mission("m1", claimant="node-a", token="t1", now=T0)
    node.renew_claim("m1", token="t1", now=T0 + 30)

    cancelled = mcp.advance_mission("m1", "cancel:operator stop")
    mcp.flush()

    assert cancelled.status == MissionStatus.CANCELLED
    on_disk = _fresh(tmp_path)
    assert on_disk.get_mission("m1").status == MissionStatus.CANCELLED
    assert [r.outcome.value for r in on_disk.list_receipts(mission_id="m1")] == ["cancelled"]
    # and the node finds out: it can neither renew nor report a result
    with pytest.raises(StaleClaim):
        node.renew_claim("m1", token="t1")
    with pytest.raises(StaleClaim):
        node.complete_mission("m1", succeeded=True, result="late", claim_token="t1")


def test_an_action_invalid_against_the_current_record_writes_nothing(tmp_path):
    seed = _fresh(tmp_path)
    _queued(seed, "m1", node_id=None)
    stale = _fresh(tmp_path)
    finisher = _fresh(tmp_path)
    finisher.advance_mission("m1", "start")
    finisher.advance_mission("m1", "succeed")

    with pytest.raises(ValueError):
        stale.advance_mission("m1", "start")  # its copy says queued; the record says done

    assert _fresh(tmp_path).get_mission("m1").status == MissionStatus.SUCCEEDED
