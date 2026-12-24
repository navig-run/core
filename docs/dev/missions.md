# Distributed missions — who runs a mission, and who decides

A Mission carries a `node_id`. Until 2026-10-28 nothing read it: `missions/executor.py` runs a
mission **locally** through the agent loop, and `node_id` was recorded metadata. A node registry
with no consumer is an inventory, not a scheduler. `missions/claimer.py` is the consumer.

## The protocol

```
node → brain   GET  /runtime/missions?node_id=<self>&status=queued
node → brain   POST /runtime/missions/{id}/advance  {"action": "start"}     ← the claim
node           run the mission
node → brain   POST /runtime/missions/{id}/complete {"outcome", "output"|"error"}
                                                           ← signs an ExecutionReceipt
```

Three properties are load-bearing, and each is pinned by a test:

| Property | Why it matters |
|---|---|
| A lost claim is never executed | claiming is a compare-and-set on the mission's own state machine (`queued` → `running`), so the loser is told, not guessed at |
| An empty queue is idle, not broken | a node polling all night must not log an error per poll |
| Every claimed mission closes with a receipt | a mission left in `running` is invisible work; a failure closes as a *failed* mission with its reason attached |

`409` and `404` both mean "not ours" — another node won it, or it is gone. The claimer moves to
the next queued mission rather than failing.

## Running a worker

```bash
navig missions work --once                  # one poll against this install's store (the brain)
navig missions work --url http://brain:8789 --token … --loop --interval 30
```

`--url` empty means *this process holds the store* — the brain's own case, where the transport is
`StoreTransport`. Otherwise `HttpTransport` drives the brain over the runtime API it already
serves. `--node-id` defaults to the hostname. `--json` prints one object per poll, for a supervisor.

The store transport flushes after every mutation. Without that, a claim and its signed receipt
live only in the worker process, and the next `RuntimeStore()` loads the mission still `queued` —
work that happened and left no trace.

## Capabilities a node admits

`missions/claimer.py` keeps an explicit registry (`_EXECUTORS`) and refuses anything else with
`UnknownCapability`, which closes the mission as **failed** with the reason. Refusing loudly is the
point: a node that reports success for work it cannot do is worse than one that reports it cannot.

| Capability | What it does |
|---|---|
| `readiness.probe` | runs `navig.readiness.remote_dev.assess` on this machine and returns the six capability verdicts that `navig doctor remote-dev` prints |

A new capability is a function in `_EXECUTORS`; it gets the claim protocol, the receipt and the
CLI for free.

## What this does not do yet

- **No background reaper.** A claim carries a lease (`DEFAULT_CLAIM_SECS`, or the mission's
  `timeout_secs`, extended by `POST /runtime/missions/{id}/advance {"action": "renew"}`), and the
  next claim attempt or a process restart times an expired one out. Nothing sweeps the queue on
  its own, so a mission whose lease expired while no other worker was polling stays `running`
  until a claim attempt or recovery touches it.
- **No streaming.** The executor's SSE `mission_state` emission is not wired into this path.
- **One mission per poll.** Deliberate for the first slice: concurrency is a decision that needs
  its own fencing design, not a loop variable.

## Two things that bit, and are now pinned

**The completion route does not speak the store's language.** `POST /runtime/missions/{id}/complete`
takes `{outcome, output, error}` — not the store's `{succeeded, result}`. Sending the store's
spelling is silently lossy rather than obviously wrong: `outcome` defaults to `"success"`, so the
mission reports success while `output` is dropped and the receipt's `result_digest` covers nothing.
Measured against the live gateway on 2026-10-28: a mission came back `succeeded` with
`result: null`. `test_http_complete_speaks_the_route_contract_not_the_store_spelling` pins it.

**A node credential pins both sides of the queue.** The token used to be the installation-wide
bearer, so `--node-id` was whatever the caller said: a mission addressed to `outpost` was claimed
from the workstation and its result was attributed to `outpost` while describing the workstation.
The probe was honest about the machine it ran on — the *attribution* was the lie.

The runtime mission routes also accept a per-node token from `gateway.auth.node_tokens`, a mapping
of `node_id → token`:

```bash
navig config set gateway.auth.node_tokens.outpost <token>   # one per worker node
navig missions work --url http://brain:8789 --token <token> --loop --interval 30
```

The configured node id is pinned to the credential, not to the request or CLI flag:

- `GET /runtime/missions` always filters to the credential's node; asking for another `node_id` is
  a `403`.
- `GET /runtime/missions/{id}`, `complete`, and `advance` (`start`, `renew`) refuse a mission
  addressed to a different node with a `403`.
- `start` records the credential's node id as the claimant, whatever `claimant` the body carries.
- Any other `advance` action is refused with a `403` — a node may only start or renew its own
  claim, never succeed, fail, cancel or timeout.
- Mission creation, the node registry and receipts stay operator-token only: a node credential
  is useless anywhere outside the runtime mission routes and is a `401` everywhere else.

The operator token keeps its full authority. Without per-node tokens configured, behaviour is
exactly what it was.
