"""`navig serve` — the loopback OpenAI-compatible facade.

Deliberately mostly sync: the handlers are thin adapters over the pure functions
tested here, so the contract — the four refusals (non-loopback peers, missing tokens,
exhausted budgets, a second surface reachable with the same token) — is proved without
a socket. One test breaks that rule on purpose: the SSE endpoint is wired, framed and
charged end to end over a real loopback connection, because framing is exactly the
thing a unit test cannot see.
"""

from __future__ import annotations

import json

import pytest

from navig.gateway.routes.openai import (
    SERVE_HOST,
    SERVE_PORT,
    TOKEN_PREFIX,
    ServeAuthError,
    ServeBudgetError,
    ServeError,
    ServeForbiddenError,
    TokenStore,
    authenticate,
    bearer_from_header,
    chat_payload,
    check_budget,
    is_loopback,
    log_receipt,
    models_payload,
    parse_chat_request,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def store(tmp_path) -> TokenStore:
    return TokenStore(tmp_path / "tokens.json")


class TestTokenStore:
    def test_a_minted_token_is_prefixed_and_readable(self, store):
        record = store.mint(label="kilo", space="navig", budget_usd=5.0)
        assert record.token.startswith(TOKEN_PREFIX)
        assert len(record.token) > 16
        assert store.get(record.token) is not None

    def test_the_store_round_trips_through_disk(self, tmp_path):
        path = tmp_path / "tokens.json"
        TokenStore(path).mint(label="a", budget_usd=1.0)
        # a fresh instance must see it — otherwise every `navig serve start` says "no tokens"
        assert len(TokenStore(path).load()) == 1

    def test_the_secret_is_never_in_the_public_view(self, store):
        record = store.mint(label="leak-check")
        assert "token" not in record.to_public()

    def test_charge_accumulates_and_counts(self, store):
        record = store.mint(label="meter", budget_usd=1.0)
        store.charge(record.token, 0.25)
        store.charge(record.token, 0.10)
        after = store.get(record.token)
        assert after is not None
        assert after.spent_usd == pytest.approx(0.35)
        assert after.requests == 2

    def test_revoke_removes_it_immediately(self, store):
        record = store.mint(label="temp")
        assert store.revoke(record.token) is True
        assert store.get(record.token) is None
        assert store.revoke(record.token) is False

    def test_a_corrupt_store_refuses_instead_of_serving_open(self, tmp_path):
        path = tmp_path / "tokens.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(ServeError, match="unreadable"):
            TokenStore(path).load()


class TestAuth:
    @pytest.mark.parametrize(
        "header,expected",
        [
            ("Bearer nv_abc", "nv_abc"),
            ("bearer nv_abc", "nv_abc"),
            ("  Bearer   nv_abc  ", "nv_abc"),
            ("nv_abc", ""),
            ("Basic nv_abc", ""),
            ("", ""),
            (None, ""),
        ],
    )
    def test_bearer_parsing(self, header, expected):
        assert bearer_from_header(header) == expected

    def test_a_missing_token_says_how_to_mint_one(self, store):
        with pytest.raises(ServeAuthError, match="navig serve token new"):
            authenticate(store, None)

    def test_an_unknown_token_is_refused(self, store):
        with pytest.raises(ServeAuthError, match="unknown or revoked"):
            authenticate(store, "Bearer nv_nope")

    def test_a_valid_token_returns_its_record(self, store):
        record = store.mint(label="ok", budget_usd=2.0)
        got = authenticate(store, f"Bearer {record.token}")
        assert got.label == "ok"


class TestLoopback:
    @pytest.mark.parametrize(
        "remote,ok",
        [("127.0.0.1", True), ("127.1.2.3", True), ("::1", True), ("[::1]", True),
         ("localhost", True), ("8.8.8.8", False), ("192.168.1.10", False), (None, False), ("", False)],
    )
    def test_only_this_machine(self, remote, ok):
        assert is_loopback(remote) is ok

    def test_the_refusal_is_a_403_with_a_reason(self):
        exc = ServeForbiddenError("nope")
        assert exc.status == 403
        assert exc.payload()["error"]["code"] == "permission_error"


class TestBudget:
    def test_no_budget_means_no_cap(self, store):
        record = store.mint(label="unbounded", budget_usd=0.0)
        check_budget(record)  # must not raise

    def test_a_token_inside_its_budget_passes(self, store):
        record = store.mint(label="fine", budget_usd=2.0)
        store.charge(record.token, 1.5)
        check_budget(store.get(record.token))

    def test_an_exhausted_budget_refuses_before_the_call(self, store):
        record = store.mint(label="spent", budget_usd=1.0)
        store.charge(record.token, 1.0)
        with pytest.raises(ServeBudgetError, match="has spent"):
            check_budget(store.get(record.token))

    def test_extra_reservation_can_trip_it(self, store):
        record = store.mint(label="near", budget_usd=1.0)
        store.charge(record.token, 0.9)
        with pytest.raises(ServeBudgetError):
            check_budget(store.get(record.token), extra_usd=0.2)


class TestRequest:
    def test_a_normal_request_parses(self):
        parsed = parse_chat_request(
            {
                "model": "zai:glm-5.3-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "temperature": 0.2,
                "max_tokens": 100,
            }
        )
        assert parsed.model == "zai:glm-5.3-flash"
        assert parsed.messages == [{"role": "user", "content": "hi"}]
        assert parsed.temperature == 0.2 and parsed.max_tokens == 100

    def test_streaming_is_accepted_and_marked_on_the_request(self):
        parsed = parse_chat_request(
            {"model": "zai", "messages": [{"role": "user", "content": "hi"}], "stream": True}
        )
        assert parsed.stream is True

    def test_a_plain_request_is_not_marked_streaming(self):
        parsed = parse_chat_request(
            {"model": "zai", "messages": [{"role": "user", "content": "hi"}]}
        )
        assert parsed.stream is False

    def test_a_missing_model_teaches_the_two_forms(self):
        with pytest.raises(ServeError, match=r"provider:model-id"):
            parse_chat_request({"messages": [{"role": "user", "content": "hi"}]})

    def test_content_parts_are_concatenated(self):
        parsed = parse_chat_request(
            {
                "model": "mimo",
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}],
                    }
                ],
            }
        )
        assert parsed.messages[0]["content"] == "one\ntwo"

    def test_an_empty_message_list_is_refused(self):
        with pytest.raises(ServeError, match="non-empty array"):
            parse_chat_request({"model": "zai", "messages": []})

    def test_a_bad_message_names_its_index(self):
        with pytest.raises(ServeError, match=r"messages\[1\]"):
            parse_chat_request({"model": "zai", "messages": [{"role": "user"}, "nope"]})

    def test_a_colon_means_model_override_and_a_bare_id_means_provider(self):
        override = parse_chat_request(
            {"model": "zai:glm-5.3", "messages": [{"role": "user", "content": "x"}]}
        ).llm_kwargs()
        assert override["model_override"] == "zai:glm-5.3"
        assert "provider_override" not in override

        provider = parse_chat_request(
            {"model": "zai", "messages": [{"role": "user", "content": "x"}]}
        ).llm_kwargs()
        # llm_generate ignores a provider sent without a model.
        assert provider["model_override"].startswith("zai:")
        assert "provider_override" not in provider


class TestPayloads:
    def test_models_lists_the_priced_catalog_in_round_trip_ids(self):
        payload = models_payload()
        assert payload["object"] == "list"
        ids = {row["id"] for row in payload["data"]}
        assert {"zai:glm-5.3-flash", "mimo:mimo-v2.6-flash", "deepseek:deepseek-flash"} <= ids
        # the picker's id must be exactly what the facade accepts back
        assert all(row["id"].count(":") == 1 for row in payload["data"])

    def test_a_chat_completion_carries_the_cost_not_a_fake_usage(self):
        payload = chat_payload("hello", "zai:glm-5.3-flash", cost_usd=0.0123)
        assert payload["object"] == "chat.completion"
        assert payload["choices"][0]["message"] == {"role": "assistant", "content": "hello"}
        assert "usage" not in payload, "a faked token count is worse than none"
        assert payload["x_navig"]["cost_usd"] == pytest.approx(0.0123)

    @pytest.mark.parametrize(
        "exc,status,code",
        [
            (ServeAuthError("x"), 401, "invalid_api_key"),
            (ServeForbiddenError("x"), 403, "permission_error"),
            (ServeBudgetError("x"), 429, "budget_exhausted"),
            (ServeError("x"), 400, "invalid_request_error"),
        ],
    )
    def test_errors_are_openai_shaped(self, exc, status, code):
        payload = exc.payload()
        assert exc.status == status
        assert payload["error"] == {"message": "x", "type": code, "code": code}


class TestReceipts:
    def test_receipts_are_written_and_bounded(self, tmp_path):
        path = tmp_path / "requests.jsonl"
        for index in range(505):
            log_receipt({"ts": index, "status": 200}, path=path)
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 500, "the log must stay bounded"
        assert json.loads(lines[-1])["ts"] == 504

    def test_a_failed_write_never_raises(self, tmp_path):
        # a directory where a file should be: the log is best-effort, the call must still land
        log_receipt({"ts": 1}, path=tmp_path)


class TestEndpointContract:
    def test_the_port_and_host_are_the_documented_ones(self):
        assert (SERVE_HOST, SERVE_PORT) == ("127.0.0.1", 8788)


class TestStreamingPayloads:
    """The SSE surface, in the exact shape a streaming client parses."""

    def test_a_delta_chunk_is_openai_shaped(self):
        from navig.gateway.routes.openai import chunk_payload

        payload = chunk_payload(
            id="chatcmpl-abc", created=1700000000, model="zai:glm-5.3-flash",
            delta={"content": "Hel"},
        )
        assert payload["object"] == "chat.completion.chunk"
        assert payload["choices"] == [
            {"index": 0, "delta": {"content": "Hel"}, "finish_reason": None}
        ]
        assert "usage" not in payload, "usage rides the final chunk only"

    def test_only_the_final_chunk_carries_the_reason_and_usage(self):
        from navig.gateway.routes.openai import chunk_payload

        payload = chunk_payload(
            id="chatcmpl-abc", created=1700000000, model="zai:glm-5.3-flash",
            delta={}, finish_reason="stop",
            usage={"prompt_tokens": 7, "completion_tokens": 2},
        )
        assert payload["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
        assert payload["usage"] == {"prompt_tokens": 7, "completion_tokens": 2}

    def test_sse_framing_is_data_compact_json_blank_line(self):
        from navig.gateway.routes.openai import sse

        text = sse({"a": 1, "b": "x"})
        assert isinstance(text, bytes), "StreamResponse.write refuses str"
        assert text.startswith(b"data: ") and text.endswith(b"\n\n")
        assert json.loads(text[len(b"data: "):].strip()) == {"a": 1, "b": "x"}
        assert b", " not in text, "SSE carries compact JSON; a pretty dump breaks naive splitters"

    def test_the_done_sentinel_is_the_openai_one_byte_for_byte(self):
        from navig.gateway.routes.openai import SSE_DONE

        assert SSE_DONE == b"data: [DONE]\n\n"


class _Tracker:
    """A session meter stand-in: records land, totals move, nothing global leaks."""

    def __init__(self, cost: float = 0.0):
        self.cost = cost
        self.records: list[tuple] = []

    def total_cost_usd(self) -> float:
        return self.cost

    def record(self, model, input_tokens=0, output_tokens=0, cache_read_tokens=0, **_):
        self.records.append((model, input_tokens, output_tokens, cache_read_tokens))
        self.cost += 0.01


class TestRequestCost:
    def test_reported_usage_is_priced_and_recorded_once(self, monkeypatch):
        from navig.gateway.routes.openai import _usage_cost

        tracker = _Tracker()
        monkeypatch.setattr("navig.cost_tracker.get_session_tracker", lambda: tracker)
        cost = _usage_cost("glm-5.3-flash", "zai", {"prompt_tokens": 7, "completion_tokens": 2})

        assert cost > 0, "a call that reported tokens must not bill $0.00"
        assert tracker.records == [("glm-5.3-flash", 7, 2, 0)]

    def test_another_request_s_spend_is_never_charged_to_this_one(self, monkeypatch):
        """The session meter is process-global: an overlapping call moves it."""
        from navig.gateway.routes.openai import _usage_cost

        tracker = _Tracker(cost=250.0)
        monkeypatch.setattr("navig.cost_tracker.get_session_tracker", lambda: tracker)
        usage = {"prompt_tokens": 7, "completion_tokens": 2}

        assert _usage_cost("glm-5.3-flash", "zai", usage) < 1.0
        assert len(tracker.records) == 1

    def test_no_tokens_bills_nothing(self):
        from navig.gateway.routes.openai import _estimated_usage, _usage_cost

        assert _estimated_usage([{"role": "user", "content": "hi"}], "") is None
        assert _usage_cost("glm-5.3-flash", "zai", None) == 0.0


async def test_a_json_completion_is_charged(monkeypatch, tmp_path):
    """End to end: the non-streaming path records its usage and moves the budget."""
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.routes import openai as mod

    calls: list[dict] = []

    def fake_rich(**kwargs):
        calls.append(kwargs)
        return "Hello", 1000, 500, {}

    monkeypatch.setattr("navig.llm.generate._call_provider_rich", fake_rich)
    monkeypatch.setattr("navig.cost_tracker.get_session_tracker", lambda: _Tracker())

    store = mod.TokenStore(tmp_path / "tokens.json")
    record = store.mint(label="json", budget_usd=1.0)
    client = TestClient(TestServer(mod.make_app(store)))
    await client.start_server()
    try:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": "zai", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {record.token}"},
        )
        assert resp.status == 200
        body = await resp.json()
    finally:
        await client.close()

    assert calls[0]["provider"] == "zai", "a bare provider id must reach that provider"
    assert calls[0]["model"]
    assert body["x_navig"]["cost_usd"] > 0
    assert store.get(record.token).spent_usd > 0


async def test_the_stream_endpoint_emits_sse_and_charges_for_it(monkeypatch, tmp_path):
    """End to end over a real socket: headers, framing, order, sentinel, and the charge.

    The provider primitive and the session meter are both stubbed — the first so no
    network call is ever made, the second because recording into the process-global
    session tracker is how a test poisons every later test in the run.
    """
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.routes import openai as mod

    def fake_stream(**kwargs):
        assert kwargs["model_override"] == "zai:glm-5.3-flash", "the parsed request must drive it"
        return iter(
            [
                SimpleNamespace(delta="Hel", usage=None, model="glm-5.3-flash", finish_reason=None),
                SimpleNamespace(
                    delta="lo",
                    usage={"prompt_tokens": 7, "completion_tokens": 2},
                    model="glm-5.3-flash",
                    finish_reason=None,
                ),
                SimpleNamespace(delta=None, usage=None, model=None, finish_reason="stop"),
            ]
        )

    tracker = _Tracker()
    monkeypatch.setattr("navig.llm.generate.llm_generate_stream", fake_stream)
    monkeypatch.setattr("navig.cost_tracker.get_session_tracker", lambda: tracker)

    store = mod.TokenStore(tmp_path / "tokens.json")
    record = store.mint(label="stream", budget_usd=1.0)
    client = TestClient(TestServer(mod.make_app(store)))
    await client.start_server()
    try:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "zai:glm-5.3-flash",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers={"Authorization": f"Bearer {record.token}"},
        )
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/event-stream")
        body = await resp.text()
    finally:
        await client.close()

    events = [line[len("data: "):] for line in body.splitlines() if line.startswith("data: ")]
    assert events[-1] == "[DONE]", "the stream must end on the OpenAI sentinel"
    assert body.endswith("data: [DONE]\n\n")

    chunks = [json.loads(event) for event in events[:-1]]
    assert [c["choices"][0]["delta"].get("content") for c in chunks] == ["Hel", "lo", None]
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[0]["object"] == "chat.completion.chunk"

    after = store.get(record.token)
    assert after is not None and after.spent_usd > 0, "a streamed call must charge its budget"
