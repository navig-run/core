- **Missions: one claim, one execution, an honest end after a crash.** A mission claim is now a
  compare-and-set on the store ON DISK under its lock (`RuntimeStore.claim_mission`), so the
  gateway and `navig missions work` can no longer both win the same mission, and a stale
  `flush()` no longer rolls a claim back to `queued` or drops missions another process created
  (rows merge on a per-mission `metadata.revision`). A claim carries a token and a deadline: a
  retried claim or completion with the same token is idempotent (the first receipt is
  replayed), a node whose claim was timed out or superseded is refused with `409 stale_claim`,
  and a claim past its deadline is closed `timed_out`. A mission RUNNING when the Brain stopped
  is closed `failed` ("interrupted") at the next boot — never re-run automatically. Missions
  addressed to a node are left for that node's claimer instead of being run by the Brain's
  executor, and the executor refuses to start work when the Brain fence is stale or unknown.
- **A Brain that loses a takeover while running stands down.** The lease heartbeat reports a
  proven takeover (stale epoch — an authority outage never counts), and the gateway stops
  Telegram delivery and the mission scheduler and records a `brain_ownership_refused`
  incident; board runs are fenced too (`MissionRefused`). Interrupted-mission recovery now
  runs even with the autonomous loop off (the scheduler's recovery-only mode).
