- **`navig serve` — a loopback OpenAI-compatible endpoint (127.0.0.1:8788/v1).** Any
  OpenAI-shaped coding client (Kilo, opencode, Cline, Roo, crush, goose, Continue, Aider,
  OpenHands) talks to NAVIG instead of to a provider: NAVIG holds the keys, prices the call
  and enforces a per-token budget. `navig serve token new --budget <usd>` mints an `nv_` token
  once, `navig serve info` prints the exact settings per client, `navig serve status` reports
  listening/spent/tokens. The refusals are the safety: a non-loopback peer is 403 before auth
  is attempted, an unknown or revoked token is 401, an exhausted budget is 429 before the
  upstream call, and a corrupt token store refuses to serve rather than serving open.
  `stream: true` answers `text/event-stream` with OpenAI's `chat.completion.chunk` shape,
  a `finish_reason`, a metered charge and `data: [DONE]`. See `docs/reference/navig-serve.md`.
- **z.ai (GLM) and DeepSeek join the provider catalog, priced.** `zai:glm-5.3*` and
  `deepseek:deepseek-flash` / `deepseek-v4-pro` get builtin catalog entries, factory
  implementations and env keys, and `PRICE_TABLE` gains audited rows for them plus MiMo — an
  unpriced turn used to read $0.000000 while the real bill was not zero. `navig cost history`
  re-prices zero-cost sessions on read.
- **`navig ai route [--explain]` dry-runs the router without spending a token.** Two offline
  readings of one prompt: the class (`routing_strategy`: SIMPLE → AGENTIC with score,
  confidence and the signals that earned it) and the slot (`model_router`'s pick from
  `navig mode route show`), plus the price the meter itself will bill — so the number quoted
  can never be lower than what `navig cost` records. `--explain` adds the signals, the slot's
  reason, the `PRICE_TABLE` row and the provider's key/env var; `--json` is one parseable
  document with nothing else on stdout. A model with no price row says so instead of reading
  $0.00 as if free.
