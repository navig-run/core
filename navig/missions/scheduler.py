"""
MissionScheduler — the autonomous tick + restart-recovery backstop.

v1 responsibility: re-drive missions that are persisted as QUEUED but aren't
being handled by the executor — i.e. missions orphaned by a daemon restart. The
live ``submit`` path already spawns a task for each new mission, so this is a
safety net, not the primary driver.

Pattern-matches HeartbeatRunner (start / stop, a single asyncio.Task loop). Gated
off with the rest of the autonomous layer via ``missions.autonomous_enabled``.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any

logger = logging.getLogger(__name__)

#: How many of the Brain's own queued missions one sweep re-drives.
SWEEP_BATCH = 100


class MissionScheduler:
    def __init__(self, gateway: Any, executor: Any, *, interval_secs: int = 300) -> None:
        self.gateway = gateway
        self.executor = executor
        self.interval_secs = max(30, int(interval_secs))
        self._task: asyncio.Task | None = None
        self._running = False
        self._dispatched: set[str] = set()
        self._recovery_only = False
        #: Boot recovery stays owed until it has actually RUN (fence ok, store read):
        #: an authority blip at startup must not skip it for the life of the process.
        self._boot_recovery_pending = True

    @property
    def running(self) -> bool:
        return self._running

    async def start(self, *, recovery_only: bool = False) -> None:
        """Start the loop. ``recovery_only`` closes interrupted missions and expired
        claims but never re-drives queued work — the mode used when the autonomous
        layer is off, because an honest end for a crashed mission is not autonomy."""
        if self._running:
            return
        self._running = True
        self._recovery_only = recovery_only
        await self.recover_interrupted(boot=True)
        if not recovery_only:
            await self._sweep()  # immediate recovery of orphaned missions
        self._task = asyncio.create_task(self._loop())
        logger.info(
            "MissionScheduler started (interval=%ss%s)",
            self.interval_secs,
            ", recovery only" if recovery_only else "",
        )

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.interval_secs)
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            try:
                if self._recovery_only:
                    await self.recover_interrupted(boot=False)
                else:
                    await self._sweep()
            except Exception as exc:  # noqa: BLE001
                logger.debug("MissionScheduler sweep error: %s", exc)

    async def recover_interrupted(self, *, boot: bool = False) -> list[Any]:
        """Close RUNNING missions nobody is executing (see ``RuntimeStore.recover_interrupted``).

        At boot an unclaimed RUNNING mission was interrupted by the restart; at any time
        a node claim past its deadline means the node is gone. Nothing is re-run. Only
        the owning Brain does this: a fenced-out process leaves the record alone.
        """
        recover = getattr(self.executor.store, "recover_interrupted", None)
        if not callable(recover):
            return []
        try:
            from navig.brain import guard as _brain_guard  # noqa: PLC0415

            if await asyncio.to_thread(_brain_guard.fence_state, who="missions") != (
                _brain_guard.FENCE_OK
            ):
                return []
            as_boot = boot or self._boot_recovery_pending
            closed = await asyncio.to_thread(
                recover, active=set(self.executor.active), boot=as_boot
            )
            if as_boot:
                self._boot_recovery_pending = False
        except Exception as exc:  # noqa: BLE001 — recovery must never break the loop
            logger.warning("MissionScheduler interrupted-mission recovery failed: %s", exc)
            return []
        for mission in closed:
            logger.warning(
                "MissionScheduler closed interrupted mission %s as %s: %s",
                mission.mission_id[:8],
                mission.status.value,
                mission.error,
            )
        return closed

    async def _sweep(self) -> None:
        """Re-drive any QUEUED mission the executor isn't already handling.

        Missions addressed to a node are skipped: they wait for that node's claimer.
        """
        from navig.contracts.mission import MissionStatus

        await self.recover_interrupted(boot=False)

        try:
            # Filter node-addressed missions BEFORE the cap: taking the 100 newest and
            # then skipping node missions let an offline node's backlog starve the
            # Brain's own orphaned work for good.
            queued = [
                m
                for m in self.executor.store.list_missions(
                    status=MissionStatus.QUEUED, limit=sys.maxsize
                )
                if not getattr(m, "node_id", None)
            ][:SWEEP_BATCH]
        except Exception as exc:  # noqa: BLE001
            logger.debug("MissionScheduler list_missions failed: %s", exc)
            return

        # Prune dispatched ids that are no longer queued/active so the set can't grow for the
        # daemon's whole life — once a mission leaves QUEUED, executor.active (or its terminal
        # state) already prevents re-dispatch, making the _dispatched entry dead weight.
        self._dispatched &= {m.mission_id for m in queued} | set(self.executor.active)

        for m in queued:
            mid = m.mission_id
            # Skip missions already in-flight (incl. awaiting approval) or ones
            # we've already handed back to the executor this process lifetime.
            if mid in self.executor.active or mid in self._dispatched:
                continue
            try:
                await self.executor.submit(m)
                # Mark handed-back only AFTER a successful submit. Marking on the ATTEMPT
                # stranded any mission whose resume transiently failed (a store flush /
                # SSE emit blip): it stayed QUEUED yet was never retried this process
                # lifetime — the exact orphan this safety net exists to recover.
                self._dispatched.add(mid)
                logger.info("MissionScheduler recovered orphaned mission %s", mid[:8])
            except Exception as exc:  # noqa: BLE001
                # Leave mid OUT of _dispatched so a transient failure is retried next
                # sweep (~interval_secs). A permanently-broken submit just re-logs slowly.
                logger.warning("MissionScheduler failed to resume %s: %s", mid[:8], exc)
