"""`navig serve` — the OpenAI-compatible facade on the loopback port.

Point any OpenAI-shaped client (Kilo Code, opencode, Cline, Roo, crush, goose, Continue,
Aider, OpenHands) at this machine instead of at a provider:

    base_url = http://127.0.0.1:<gateway-port>/v1
    api_key  = nv_<scoped token from `navig serve token new`>

Why this exists: a client list is a popularity contest; a provider endpoint is a dependency.
OpenRouter never won the client race — it became the column every client points at. This is
NAVIG's column, and it carries the three things only NAVIG has: the key lives in the vault (not
in the client's config), the price comes from the audited table, and the budget is enforced
**before** the call with a receipt afterwards.

Security posture — each of these is deliberate, do not relax one:

* **Loopback only.** A peer that is not 127.0.0.1/::1 is refused regardless of bind address.
  A browser tab can reach localhost, so the token is what stands between a stray page and the
  user's provider keys.
* **A scoped token, never the deck key.** `nv_…`, per space, revocable, budgeted. It cannot
  reach `/api/deck/*`: this module only answers `/v1/*`.
* **Off by default.** Routes register only when `serve.enabled` is true.
* **Refusals are logged with the reason.** An endpoint that fails silently is indistinguishable
  from one that is not running.

Everything below the handlers is sync and pure, because the suite has no async plugin: the
handlers are thin adapters over these functions.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOKEN_PREFIX = "nv_"
#: The facade's own port. Fixed and documented because clients paste it into a settings field;
#: 8788 sits next to the gateway's 7432-deck / daemon ports without colliding.
SERVE_PORT = 8788
#: Bind address. Not configurable on purpose — a model endpoint on a LAN interface is a
#: different product with different threat model, and nobody has asked for it.
SERVE_HOST = "127.0.0.1"
#: How many request receipts to keep. A serve log is an audit trail, not a database.
REQUEST_LOG_KEEP = 500


# ── errors ─────────────────────────────────────────────────────────────────


class ServeError(Exception):
    """Base for facade refusals. Carries the HTTP status and the OpenAI error type."""

    status = 400
    code = "invalid_request_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message

    def payload(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.code, "code": self.code}}


class ServeAuthError(ServeError):
    status = 401
    code = "invalid_api_key"


class ServeForbiddenError(ServeError):
    """Not a loopback peer — the request is refused before auth is even attempted."""

    status = 403
    code = "permission_error"


class ServeBudgetError(ServeError):
    status = 429
    code = "budget_exhausted"


# ── token store ────────────────────────────────────────────────────────────


def serve_dir() -> Path:
    """``<config>/serve`` — tokens and receipts.

    ``NAVIG_SERVE_DIR`` overrides it, which is how the tests stay off the real directory.

    No ``Path.home() / ".navig"`` fallback: this module ships INSIDE navig, so
    ``navig.platform.paths.config_dir`` is always importable, and a hardcoded home would
    split the brain the moment ``NAVIG_CONFIG_DIR`` is set — tokens written to one dir,
    read from another. ``tests/platform/test_no_hardcoded_home.py`` pins exactly that.
    """
    override = os.environ.get("NAVIG_SERVE_DIR")
    if override:
        return Path(override)
    from navig.platform.paths import config_dir

    return config_dir() / "serve"


@dataclass
class ServeToken:
    """One scoped credential: what it is for, what it may spend, what it has spent."""

    token: str
    label: str = ""
    space: str = ""
    budget_usd: float = 0.0  # 0 = no budget (explicit, not a default of "unlimited")
    spent_usd: float = 0.0
    requests: int = 0
    created_at: float = field(default_factory=time.time)
    last_used: float | None = None

    @property
    def remaining_usd(self) -> float | None:
        if self.budget_usd <= 0:
            return None
        return max(0.0, self.budget_usd - self.spent_usd)

    def to_public(self) -> dict[str, Any]:
        """Everything except the secret itself."""
        data = asdict(self)
        data.pop("token", None)
        data["remaining_usd"] = self.remaining_usd
        return data


class TokenStore:
    """A JSON file of scoped tokens. Small, auditable, and easy to revoke by hand."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else serve_dir() / "tokens.json"

    # ── io ──────────────────────────────────────────────────────────────
    def load(self) -> dict[str, ServeToken]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            # A corrupt store must refuse to serve, not silently mint an open endpoint.
            raise ServeError(f"token store is unreadable ({self.path}): {exc}") from exc
        tokens: dict[str, ServeToken] = {}
        for token, data in (raw.get("tokens") or {}).items():
            if not isinstance(data, dict):
                continue
            tokens[token] = ServeToken(
                token=token,
                label=str(data.get("label") or ""),
                space=str(data.get("space") or ""),
                budget_usd=float(data.get("budget_usd") or 0.0),
                spent_usd=float(data.get("spent_usd") or 0.0),
                requests=int(data.get("requests") or 0),
                created_at=float(data.get("created_at") or time.time()),
                last_used=data.get("last_used"),
            )
        return tokens

    def save(self, tokens: dict[str, ServeToken]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "tokens": {t: asdict(tok) for t, tok in tokens.items()}}
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        try:  # 0600: the file holds credentials, not preferences
            os.chmod(self.path, 0o600)
        except OSError:  # pragma: no cover - Windows
            pass

    # ── operations ──────────────────────────────────────────────────────
    def mint(self, *, label: str = "", space: str = "", budget_usd: float = 0.0) -> ServeToken:
        tokens = self.load()
        token = TOKEN_PREFIX + secrets.token_urlsafe(24)
        record = ServeToken(token=token, label=label, space=space, budget_usd=budget_usd)
        tokens[token] = record
        self.save(tokens)
        return record

    def get(self, token: str) -> ServeToken | None:
        return self.load().get(token)

    def revoke(self, token: str) -> bool:
        tokens = self.load()
        if token not in tokens:
            return False
        del tokens[token]
        self.save(tokens)
        return True

    def charge(self, token: str, usd: float) -> ServeToken | None:
        """Record one call's cost. Returns the updated record."""
        tokens = self.load()
        record = tokens.get(token)
        if record is None:
            return None
        record.spent_usd = round(record.spent_usd + max(usd, 0.0), 6)
        record.requests += 1
        record.last_used = time.time()
        tokens[token] = record
        self.save(tokens)
        return record


def log_receipt(entry: dict[str, Any], path: Path | None = None) -> None:
    """Append one request receipt, bounded. Never raises: a log must not fail a call."""
    target = Path(path) if path else serve_dir() / "requests.jsonl"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, default=str) + "\n")
        lines = target.read_text(encoding="utf-8").splitlines()
        if len(lines) > REQUEST_LOG_KEEP:
            target.write_text("\n".join(lines[-REQUEST_LOG_KEEP:]) + "\n", encoding="utf-8")
    except OSError as exc:  # pragma: no cover - disk full / permissions
        logger.debug("serve receipt not written: %s", exc)


# ── auth, budget, loopback ─────────────────────────────────────────────────


def bearer_from_header(header_value: str | None) -> str:
    """Extract the token from ``Authorization: Bearer nv_…``."""
    if not header_value:
        return ""
    parts = header_value.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def authenticate(store: TokenStore, header_value: str | None) -> ServeToken:
    token = bearer_from_header(header_value)
    if not token:
        raise ServeAuthError(
            "missing token — send `Authorization: Bearer nv_…` "
            "(mint one with `navig serve token new`)"
        )
    record = store.get(token)
    if record is None:
        raise ServeAuthError("unknown or revoked token — mint a new one with `navig serve token new`")
    return record


def is_loopback(remote: str | None) -> bool:
    """A peer that is this machine. Anything else is refused before auth."""
    if not remote:
        return False
    host = remote.strip("[]")
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith("127.")


def check_budget(record: ServeToken, *, extra_usd: float = 0.0) -> None:
    """Refuse BEFORE the call. ``budget_usd <= 0`` means "no budget set", not "unlimited"."""
    if record.budget_usd <= 0:
        return
    if record.spent_usd + extra_usd >= record.budget_usd:
        raise ServeBudgetError(
            f"token {record.label or 'unlabelled'} has spent ${record.spent_usd:.4f} of its "
            f"${record.budget_usd:.2f} budget — raise it with a new token "
            "(`navig serve token new --budget <usd>`)"
        )


# ── request / response translation ─────────────────────────────────────────


@dataclass
class ChatRequest:
    messages: list[dict[str, str]]
    model: str
    temperature: float | None = None
    max_tokens: int | None = None
    #: The client asked for Server-Sent Events instead of one JSON body.
    stream: bool = False
    #: ``provider:model-id`` to call, when the client named one; empty lets the router pick.
    spec: str = ""

    def llm_kwargs(self) -> dict[str, Any]:
        """Map to ``llm_generate``: a bare provider name uses its catalog head."""
        kwargs: dict[str, Any] = {
            "messages": self.messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        spec = self.spec or (self.model if ":" in self.model else "")
        if spec:
            kwargs["model_override"] = spec
        else:
            kwargs["provider_override"] = self.model
        return kwargs


def parse_chat_request(body: Any) -> ChatRequest:
    """Validate an OpenAI chat body. Errors name what is wrong, in the client's terms."""
    if not isinstance(body, dict):
        raise ServeError("body must be a JSON object")
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise ServeError("`messages` must be a non-empty array of {role, content} objects")
    messages: list[dict[str, str]] = []
    for index, item in enumerate(raw_messages):
        if not isinstance(item, dict) or "role" not in item:
            raise ServeError(f"messages[{index}] must be an object with `role` and `content`")
        content = item.get("content")
        if isinstance(content, list):  # content parts → concatenate the text ones
            content = "\n".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        messages.append({"role": str(item["role"]), "content": str(content or "")})

    model = str(body.get("model") or "").strip()
    if not model:
        raise ServeError(
            "`model` is required — use `provider:model-id` (e.g. `zai:glm-5.3-flash`) or a bare "
            "provider id to use its catalog head. `GET /v1/models` lists both forms."
        )

    temperature = body.get("temperature")
    max_tokens = body.get("max_tokens")
    return ChatRequest(
        messages=messages,
        model=model,
        temperature=float(temperature) if isinstance(temperature, (int, float)) else None,
        max_tokens=int(max_tokens) if isinstance(max_tokens, int) else None,
        stream=bool(body.get("stream")),
        spec=model if ":" in model else _catalog_head(model),
    )


def _catalog_head(provider_id: str) -> str:
    """``provider:first-model`` for a bare provider id, else "".

    ``llm_generate`` reads ``provider_override`` only beside a model, so a bare id
    sent alone was answered by whatever provider the operator had configured.
    """
    from navig.providers.types import BUILTIN_PROVIDERS

    config = BUILTIN_PROVIDERS.get(provider_id)
    if config is None or not config.models:
        return ""
    return f"{provider_id}:{config.models[0].id}"


def models_payload() -> dict[str, Any]:
    """The catalog, in the shape a client's model picker reads.

    ``provider:model-id`` is the exact string the client must send back, so the picker cannot
    produce a model the facade will refuse.
    """
    from navig.providers.types import BUILTIN_PROVIDERS

    data: list[dict[str, Any]] = []
    for provider_id, config in BUILTIN_PROVIDERS.items():
        if not getattr(config, "enabled", True):
            continue
        for model in config.models:
            data.append(
                {
                    "id": f"{provider_id}:{model.id}",
                    "object": "model",
                    "owned_by": provider_id,
                    "context_window": model.context_window,
                    "input": [i.value for i in model.input],
                }
            )
    return {"object": "list", "data": data}


def chat_payload(content: str, model: str, *, cost_usd: float = 0.0) -> dict[str, Any]:
    """An OpenAI chat completion. ``usage`` is omitted rather than faked; the cost rides
    in ``x_navig`` so a client can show it without inventing token counts."""
    return {
        "id": "chatcmpl-" + secrets.token_hex(9),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "x_navig": {"cost_usd": round(cost_usd, 6)},
    }


# ── streaming (Server-Sent Events) ─────────────────────────────────────────

#: The sentinel that ends an OpenAI SSE body, byte for byte. Bytes because aiohttp's
#: ``StreamResponse.write`` refuses str — a str write is a mid-stream TypeError.
SSE_DONE = b"data: [DONE]\n\n"


def chunk_payload(
    *,
    id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    """One ``chat.completion.chunk`` — the object every streaming client parses.

    ``usage`` rides only the final chunk and only when the provider reported it: a
    guessed token count would be worse than none (same rule as :func:`chat_payload`).
    """
    payload: dict[str, Any] = {
        "id": id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage:
        payload["usage"] = usage
    return payload


def sse(payload: dict[str, Any]) -> bytes:
    """Frame one event: ``data: `` + compact JSON + a blank line. Clients split on that."""
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


def _usage_cost(
    model: str, provider: str | None, usage: dict[str, int] | None, *, record: bool = True
) -> float:
    """Price THIS request from its own token counts, and put them in the ledger.

    Never the session meter's before/after delta: the meter is process-global, so
    a request overlapping another was charged the other one's cost.
    """
    if not usage:
        return 0.0
    from navig.cost_tracker import SessionCostTracker, _load_tracker_config, get_session_tracker

    tokens = {
        "input_tokens": int(usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or 0),
        "cache_read_tokens": int(usage.get("cache_read_tokens") or 0),
        "provider": provider,
    }
    try:
        if record:
            get_session_tracker().record(model, **tokens)
        meter = SessionCostTracker(session_id="serve-request", config=_load_tracker_config())
        meter.record(model, **tokens)
        return meter.total_cost_usd()
    except Exception as exc:  # noqa: BLE001 — pricing must never fail a response
        logger.warning("serve: could not price a request: %s", exc)
        return 0.0


def _estimated_usage(messages: list[dict[str, str]], reply: str) -> dict[str, int] | None:
    """Token counts from character counts, for a provider that reported none."""
    if not reply:
        return None
    return {
        "prompt_tokens": int(sum(len(m.get("content") or "") for m in messages) / 3.5) + 1,
        "completion_tokens": int(len(reply) / 3.5) + 1,
    }


# ── route handlers ─────────────────────────────────────────────────────────


def register(app, gateway, store: "TokenStore | None" = None) -> None:  # noqa: ANN001
    """Mount ``/v1/models`` and ``/v1/chat/completions`` on *app*."""
    from aiohttp import web

    store = store or TokenStore()

    def _guard(request):  # noqa: ANN001
        if not is_loopback(request.remote):
            raise ServeForbiddenError(
                f"refused: peer {request.remote!r} is not loopback. `navig serve` answers "
                "this machine only."
            )
        return authenticate(store, request.headers.get("Authorization"))

    async def models(request):  # noqa: ANN001
        try:
            _guard(request)
        except ServeError as exc:
            return web.json_response(exc.payload(), status=exc.status)
        return web.json_response(models_payload())

    async def chat(request):  # noqa: ANN001
        started = time.time()
        token: ServeToken | None = None
        try:
            token = _guard(request)
            check_budget(token)
            parsed = parse_chat_request(await request.json())
        except ServeError as exc:
            log_receipt(
                {
                    "ts": started,
                    "status": exc.status,
                    "code": exc.code,
                    "error": exc.message,
                    "token": getattr(token, "label", "") or "",
                }
            )
            return web.json_response(exc.payload(), status=exc.status)
        except json.JSONDecodeError:
            exc = ServeError("body is not valid JSON")
            log_receipt({"ts": started, "status": exc.status, "code": exc.code})
            return web.json_response(exc.payload(), status=exc.status)

        if parsed.stream:
            return await _stream_chat(request, parsed, token, store, started)

        try:
            content, cost = await _call(parsed)
        except Exception as exc:  # noqa: BLE001 — a provider failure is a 502, not a crash
            logger.warning("serve: provider call failed: %s", exc)
            log_receipt(
                {"ts": started, "status": 502, "code": "provider_error", "error": str(exc)[:400]}
            )
            return web.json_response(
                {
                    "error": {
                        "message": f"provider call failed: {exc}",
                        "type": "provider_error",
                        "code": "provider_error",
                    }
                },
                status=502,
            )

        updated = store.charge(token.token, cost) if token else None
        log_receipt(
            {
                "ts": started,
                "status": 200,
                "model": parsed.model,
                "chars": len(content or ""),
                "cost_usd": round(cost, 6),
                "spent_usd": round(updated.spent_usd, 6) if updated else None,
                "token": token.label if token else "",
                "latency_s": round(time.time() - started, 3),
            }
        )
        return web.json_response(chat_payload(content or "", parsed.model, cost_usd=cost))

    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)


async def _call(parsed: ChatRequest) -> tuple[str, float]:
    """Run the provider call off the event loop and return ``(text, cost_usd)``.

    ``complete_raw`` is the usage-bearing call: ``llm_generate`` returns text only and
    records nothing, so every JSON completion read $0 and no budget ever moved. The
    tokens are priced from the audited table the monthly ledger uses.
    """
    from navig.llm.generate import _parse_model_spec, complete_raw

    def run() -> tuple[str, float]:
        temperature, max_tokens, base_url = parsed.temperature, parsed.max_tokens, None
        if parsed.spec:
            provider, model = _parse_model_spec(parsed.spec)
        else:
            from navig.llm.router import resolve_llm

            resolved = resolve_llm()
            provider, model, base_url = resolved.provider, resolved.model, resolved.base_url
            temperature = resolved.temperature if temperature is None else temperature
            max_tokens = max_tokens or resolved.max_tokens
        result = complete_raw(
            parsed.messages,
            provider=provider,
            model=model,
            temperature=0.7 if temperature is None else temperature,
            max_tokens=max_tokens or 4096,
            base_url=base_url,
        )
        usage = {
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
        }
        # complete_raw already put the tokens in the ledger.
        return result.content, _usage_cost(model, provider, usage, record=False)

    return await asyncio.to_thread(run)


async def _stream_chat(request, parsed: ChatRequest, token, store, started: float):  # noqa: ANN001
    """Serve ``stream: true`` as Server-Sent Events, charged exactly like the JSON path.

    One loop, three rules:

    * **Chunks go out as they arrive.** Both the provider call and each ``next()`` run
      in a worker thread, so this never blocks the loop — and the moment
      ``llm_generate_stream`` stops pre-collecting its chunks (it returns a list today),
      serve becomes incremental with no further change here.
    * **The receipt is written either way** — 200, or 502 with the failure — because a
      stream that dies silently is the one nobody audits.
    * **The cost is metered, never assumed zero**: this request's own ``usage``, or an
      estimate from its text when the provider reported none.
    """
    from aiohttp import web

    from navig.llm.generate import llm_generate_stream

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # A proxy that buffers SSE turns a stream back into a slow body.
            "X-Accel-Buffering": "no",
        },
    )
    try:
        await resp.prepare(request)
    except Exception as exc:  # noqa: BLE001 — the client went away before the first byte
        log_receipt(
            {"ts": started, "status": 499, "code": "client_gone", "error": str(exc)[:200]}
        )
        raise

    stream_id = "chatcmpl-" + secrets.token_hex(9)
    created = int(time.time())
    text: list[str] = []
    finish_reason = "stop"
    usage: dict[str, int] | None = None
    resolved_model = parsed.spec.partition(":")[2] or parsed.model
    provider: str | None = parsed.spec.partition(":")[0] or None
    failure: str | None = None

    try:
        chunks = iter(await asyncio.to_thread(llm_generate_stream, **parsed.llm_kwargs()))
        while True:
            chunk = await asyncio.to_thread(next, chunks, None)
            if chunk is None:
                break
            if chunk.delta:
                text.append(chunk.delta)
                await resp.write(
                    sse(
                        chunk_payload(
                            id=stream_id,
                            created=created,
                            model=parsed.model,
                            delta={"content": chunk.delta},
                        )
                    )
                )
            if getattr(chunk, "usage", None):
                usage = chunk.usage
            if getattr(chunk, "model", None):
                resolved_model = chunk.model
            if getattr(chunk, "provider", None):
                provider = chunk.provider
            if getattr(chunk, "finish_reason", None):
                finish_reason = chunk.finish_reason

        await resp.write(
            sse(
                chunk_payload(
                    id=stream_id,
                    created=created,
                    model=parsed.model,
                    delta={},
                    finish_reason=finish_reason,
                    usage=usage,
                )
            )
        )
        await resp.write(SSE_DONE)
        await resp.write_eof()
    except Exception as exc:  # noqa: BLE001 — a mid-stream failure still gets a receipt
        failure = str(exc)[:400]
        logger.warning("serve: stream failed: %s", exc)
        try:
            await resp.write(
                sse(
                    {
                        "error": {
                            "message": failure,
                            "type": "provider_error",
                            "code": "provider_error",
                        }
                    }
                )
            )
            await resp.write(SSE_DONE)
            await resp.write_eof()
        except Exception:  # noqa: BLE001 — the client may already be gone
            logger.debug("serve: stream already closed when the error fired", exc_info=True)
    finally:
        cost = _usage_cost(
            resolved_model, provider, usage or _estimated_usage(parsed.messages, "".join(text))
        )
        updated = store.charge(token.token, cost) if token else None
        log_receipt(
            {
                "ts": started,
                "status": 502 if failure else 200,
                "model": parsed.model,
                "stream": True,
                "chars": len("".join(text)),
                "cost_usd": round(cost, 6),
                "spent_usd": round(updated.spent_usd, 6) if updated else None,
                "token": token.label if token else "",
                "latency_s": round(time.time() - started, 3),
                **({"error": failure} if failure else {}),
            }
        )
    return resp


def make_app(store: TokenStore | None = None):  # noqa: ANN201 - aiohttp web.Application
    """A standalone app serving ONLY ``/v1/*`` — what ``navig serve start`` runs.

    A dedicated app on its own loopback port, not a route group bolted onto the gateway: the
    model endpoint gets its own surface, its own bind and its own switch, so ``/api/deck/*`` can
    never be reached through it. Two surfaces with one token is how a token outgrows its scope.
    """
    from aiohttp import web

    app = web.Application()
    register(app, None, store=store)
    return app


__all__ = [
    "ChatRequest",
    "SERVE_HOST",
    "SERVE_PORT",
    "SSE_DONE",
    "ServeAuthError",
    "ServeBudgetError",
    "ServeError",
    "ServeForbiddenError",
    "ServeToken",
    "TOKEN_PREFIX",
    "TokenStore",
    "authenticate",
    "bearer_from_header",
    "chat_payload",
    "check_budget",
    "chunk_payload",
    "is_loopback",
    "log_receipt",
    "make_app",
    "models_payload",
    "parse_chat_request",
    "register",
    "serve_dir",
    "sse",
]
