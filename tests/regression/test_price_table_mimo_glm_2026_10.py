"""MiMo and GLM had no price, so every turn on them read $0.00.

Measured on this machine (2026-10-18): two MiMo V2.6 Flash sessions — 33.4M input,
10.0M output, 4.4M cache reads — recorded **$0.000000**. The real bill is ~$7.49.
A meter that reports zero is worse than no meter: it reads as "free" and it hides
the only number a BYO-model product exists to show.

These tests pin three things:

* the prices themselves (from z.ai's published list and the audited MiMo entry in
  ``navig/providers/registry.py``);
* that a capacity suffix (``glm-5.3-flash[1m]``, z.ai's coding-plan form) prices as
  its base model instead of falling to $0.00 — the whole coding plan bills that way;
* that a session recorded before the fix is re-priced when read, not rewritten.
"""

from __future__ import annotations

import json

import pytest

from navig.agent.usage_tracker import _lookup_price, model_price_key
from navig.cost_tracker import SessionCostTracker

pytestmark = pytest.mark.unit

#: The operator's real bundle, 2026-10-16 → 10-17, from session_costs.jsonl.
MIMO_BUNDLE = {"input": 33_375_922, "output": 10_030_950, "cache": 4_388_864}
#: 33.4M x $0.14 + 10.0M x $0.28 + 4.4M x $0.0028, per million.
MIMO_BUNDLE_USD = 7.49


class TestPrices:
    @pytest.mark.parametrize(
        "model,inp,out,cache",
        [
            ("mimo-v2.6-flash", 0.14, 0.28, 0.0028),
            ("mimo-v2.6-pro", 0.435, 0.87, 0.0036),
            ("mimo-v2.6-pro-ultraspeed", 4.35, 8.70, 0.036),
            ("glm-5.3", 1.40, 4.40, 0.26),
            ("glm-5.3-flash", 0.15, 0.50, 0.03),
            ("glm-5.3-flashx", 0.37, 1.25, 0.075),
        ],
    )
    def test_the_model_is_priced(self, model, inp, out, cache):
        assert _lookup_price(model)[:3] == (inp, out, cache)

    @pytest.mark.parametrize(
        "model,key",
        [("glm-5.3[1m]", "glm-5.3"), ("glm-5.3-flash[1m]", "glm-5.3-flash")],
    )
    def test_a_capacity_suffix_prices_as_its_base_model(self, model, key):
        """z.ai documents the 1M-context form as `<model>[1m]`. A bracket names the
        same model with a bigger window — not a different model, the way `-mini` is."""
        assert model_price_key(model, _keys()) == key
        assert _lookup_price(model)[:3] == _lookup_price(key)[:3]

    def test_an_unknown_model_with_a_capacity_suffix_is_still_unpriced(self):
        assert _lookup_price("some-local-model[1m]") == (0.0, 0.0, 0.0, 0.0)

    @pytest.mark.parametrize("provider", ["zai", "mimo"])
    def test_the_new_providers_catalog_head_is_priced(self, provider):
        """The audit property that caught grok-4.6: a catalog head with no price
        costs $0.00 on every turn, and heads are what routing picks by default."""
        from navig.agent.usage_tracker import PRICE_TABLE
        from navig.providers.registry import get_provider

        head = get_provider(provider).models[0]
        key = model_price_key(head, PRICE_TABLE)
        assert key is not None, f"{provider}'s head {head!r} has no price — it will read $0.00"
        assert sum(PRICE_TABLE[key][:2]) > 0


class TestSessionCost:
    def _tracker(self) -> SessionCostTracker:
        # No operator model_pricing: exercise the canonical PRICE_TABLE path, which
        # is the one a BYO-key install actually uses.
        return SessionCostTracker(
            session_id="t",
            config={"enabled": True, "persist": False, "history_keep": 1},
        )

    def test_a_mimo_session_is_no_longer_free(self):
        tracker = self._tracker()
        tracker.record(
            "mimo-v2.6-flash",
            input_tokens=MIMO_BUNDLE["input"],
            output_tokens=MIMO_BUNDLE["output"],
            cache_read_tokens=MIMO_BUNDLE["cache"],
        )
        cost = tracker.total_cost_usd()
        assert cost == pytest.approx(MIMO_BUNDLE_USD, rel=0.02), cost
        assert cost > 1.0, "a 43M-token session must not read as free"

    def test_a_glm_session_is_priced_and_costs_more_than_mimo(self):
        mimo, glm = self._tracker(), self._tracker()
        for tracker, model in ((mimo, "mimo-v2.6-flash"), (glm, "glm-5.3")):
            tracker.record(model, input_tokens=1_000_000, output_tokens=100_000)
        assert glm.total_cost_usd() > mimo.total_cost_usd()
        assert glm.total_cost_usd() == pytest.approx(1.4 + 0.44, rel=0.01)

    def test_the_coding_plan_id_form_is_priced(self):
        tracker = self._tracker()
        tracker.record("glm-5.3-flash[1m]", input_tokens=1_000_000, output_tokens=0)
        assert tracker.total_cost_usd() == pytest.approx(0.15, rel=0.01)


class TestHistoryRepricing:
    """`navig cost history` must show what the session cost, not what it cost the
    day it was recorded."""

    def _write(self, path, *, cost: float):  # noqa: ANN001
        line = {
            "session_id": "s-real",
            "started_at": "2026-10-16T18:53:05+00:00",
            "ended_at": "2026-10-16T21:11:36+00:00",
            "total_cost_usd": cost,
            "total_input_tokens": MIMO_BUNDLE["input"],
            "total_output_tokens": MIMO_BUNDLE["output"],
            "total_cache_read_tokens": MIMO_BUNDLE["cache"],
            "model_usage": {
                "mimo-v2.6-flash": {
                    "input_tokens": MIMO_BUNDLE["input"],
                    "output_tokens": MIMO_BUNDLE["output"],
                    "cache_read_tokens": MIMO_BUNDLE["cache"],
                    "cost_usd": cost,
                    "request_count": 120,
                }
            },
        }
        path.write_text(json.dumps(line) + "\n", encoding="utf-8")

    def test_a_zero_cost_session_is_repriced_on_read(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from navig.commands.cost import cost_app

        history = tmp_path / "session_costs.jsonl"
        self._write(history, cost=0.0)
        monkeypatch.setattr(
            SessionCostTracker, "_history_path_static", staticmethod(lambda: history)
        )

        result = CliRunner().invoke(cost_app, ["history"])
        assert result.exit_code == 0, result.output
        assert "$7.4" in result.output or "$7.5" in result.output, result.output
        assert "re-priced from the current table" in result.output
        # the file is read, never rewritten
        assert json.loads(history.read_text(encoding="utf-8"))["total_cost_usd"] == 0.0

    def test_a_recorded_cost_is_left_alone(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        from navig.commands.cost import cost_app

        history = tmp_path / "session_costs.jsonl"
        self._write(history, cost=9.99)
        monkeypatch.setattr(
            SessionCostTracker, "_history_path_static", staticmethod(lambda: history)
        )

        result = CliRunner().invoke(cost_app, ["history"])
        assert result.exit_code == 0, result.output
        assert "$9.990000" in result.output
        assert "re-priced" not in result.output


class TestDeepSeek:
    """api-docs.deepseek.com (read 2026-10-18): off-peak rates, peak is double."""

    @pytest.mark.parametrize(
        "model,inp,out,cache",
        [
            ("deepseek-flash", 0.15, 0.60, 0.003),
            ("deepseek-v4-pro", 0.66, 1.98, 0.022),
            # retired names the API still accepts and serves from Flash
            ("deepseek-chat", 0.15, 0.60, 0.003),
            ("deepseek-r1", 0.15, 0.60, 0.003),
        ],
    )
    def test_the_model_is_priced(self, model, inp, out, cache):
        assert _lookup_price(model)[:3] == (inp, out, cache)

    def test_the_model_is_pronounced_the_same_way_twice(self):
        from navig.providers.clients import get_builtin_provider
        from navig.providers.registry import get_provider

        man = get_provider("deepseek")
        assert man is not None and man.models[0] == "deepseek-flash"
        cfg = get_builtin_provider("deepseek")
        assert cfg is not None and cfg.base_url == "https://api.deepseek.com"
        assert cfg.models[0].id == "deepseek-flash"

    def test_flash_sees_images_and_pro_does_not(self):
        from navig.providers.clients import get_builtin_provider
        from navig.providers.types import ModelInput

        by_id = {m.id: m for m in get_builtin_provider("deepseek").models}
        assert ModelInput.IMAGE in by_id["deepseek-flash"].input
        assert ModelInput.IMAGE not in by_id["deepseek-v4-pro"].input

    def test_the_factory_has_the_provider(self):
        from navig.agent.llm_providers import _PROVIDER_MAP

        assert "deepseek" in _PROVIDER_MAP
        assert _PROVIDER_MAP["deepseek"].name == "deepseek"


class TestOtherGLM:
    @pytest.mark.parametrize(
        "model,inp,out",
        [
            ("glm-5.2", 1.40, 4.40),
            ("glm-5.1", 1.40, 4.40),
            ("glm-5", 1.00, 3.20),
            ("glm-4.7", 0.60, 2.20),
            ("glm-4.6", 0.60, 2.20),
        ],
    )
    def test_the_older_glm_ids_are_priced_too(self, model, inp, out):
        assert _lookup_price(model)[:2] == (inp, out)


def test_every_declared_provider_cost_has_a_meter_price():
    """The bug behind all of this: TWO price tables, one of them optional.

    A provider row that declares a cost in ``navig/providers/types.py`` must have a
    ``PRICE_TABLE`` entry, or the same model bills at list price on the wire and
    $0.00 in the meter. This is the drift guard, not a price check — the numbers
    themselves are pinned above.
    """
    from navig.agent.usage_tracker import PRICE_TABLE, model_price_key
    from navig.providers.types import BUILTIN_PROVIDERS

    missing = []
    for pid, cfg in BUILTIN_PROVIDERS.items():
        for model in cfg.models:
            declared = model.cost
            if not declared or (not declared.input and not declared.output):
                continue  # free / local rows declare 0 on purpose
            if model_price_key(model.id, PRICE_TABLE) is None:
                missing.append(f"{pid}:{model.id}")
    assert not missing, (
        "these providers declare a cost but the meter has no price — they bill "
        f"correctly and report $0.00: {missing}"
    )


def _keys() -> list[str]:
    from navig.agent.usage_tracker import PRICE_TABLE

    return list(PRICE_TABLE)
