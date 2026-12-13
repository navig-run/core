"""The Z.AI (Zhipu) GLM provider — manifest, config, endpoint shape, wiring.

Honesty note: unlike ``test_mimo_provider.py`` (audited by CALLING the endpoint
on 2026-10-13), nothing here proves the endpoint answers. These assertions pin
the shape to z.ai's published docs — ``docs.z.ai/devpack/quick-start`` for the
three base URLs and ``docs.z.ai/guides/overview/pricing`` for the per-1M prices.
When someone with a key runs a live probe, record the measurement in the
registry comment and the docstring, then raise the declared context.

The failure this file exists to prevent: z.ai publishes THREE routes and only
one of them speaks a given protocol. A provider wired to the wrong one 404s on
every turn, which reads like "the provider is down" rather than "the base URL is
wrong".
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

ZAI_IDS = ("glm-5.3", "glm-5.3-flash", "glm-5.3-flashx")


def test_manifest_exists_and_contributes(monkeypatch):
    from navig.providers.registry import get_provider

    man = get_provider("zai")
    assert man is not None, "zai manifest missing from ALL_PROVIDERS"
    for mid in ZAI_IDS:
        assert mid in man.models, f"{mid} missing from manifest"
    assert man.tier == "cloud"
    assert man.requires_key, "a cloud provider without a key cannot authenticate"
    # The first id is BOTH the credential probe and the routing substitution
    # default — it must be the model an operator expects by default.
    assert man.models[0] == "glm-5.3"
    assert "ZAI_API_KEY" in man.env_vars


def test_builtin_config_is_chat_completions_on_the_coding_route():
    from navig.providers.clients import get_builtin_provider
    from navig.providers.types import ModelApi

    cfg = get_builtin_provider("zai")
    assert cfg is not None, "zai builtin config missing from BUILTIN_PROVIDERS"
    # /api/coding/paas/v4 = Chat Completions. /api/v1 = Responses, and
    # /api/anthropic = Anthropic Messages; pairing this api shape with either
    # of those sends a body the endpoint cannot parse.
    assert cfg.base_url == "https://api.z.ai/api/coding/paas/v4"
    assert cfg.api == ModelApi.OPENAI_COMPLETIONS


def test_builtin_models_carry_published_pricing():
    from navig.providers.clients import get_builtin_provider

    by_id = {m.id: m for m in get_builtin_provider("zai").models}
    assert set(ZAI_IDS) <= set(by_id)
    headline = by_id["glm-5.3"]
    assert headline.cost and headline.cost.input == 1.4 and headline.cost.output == 4.4
    assert headline.cost.cache_read == 0.26
    flash = by_id["glm-5.3-flash"]
    assert flash.cost and flash.cost.input == 0.15 and flash.cost.output == 0.5


def test_context_is_declared_conservatively_until_audited():
    """z.ai advertises 1M on the Coding Plan behind a `[1m]` model suffix that
    has not been proven here. Over-declaring costs a 400 on a long turn;
    under-declaring only compacts early — so the declared value stays low until
    a live call raises it."""
    from navig.providers.clients import get_builtin_provider

    for m in get_builtin_provider("zai").models:
        assert m.context_window <= 200_000, (
            f"{m.id}: 1M context is documented but unproven — audit before raising"
        )


def test_only_flash_variants_claim_vision():
    """z.ai documents GLM-5.3 as text-only and FLASH as multimodal. Claiming
    VISION on the headline id routes screenshots into a model that rejects them."""
    from navig.providers.clients import get_builtin_provider
    from navig.providers.types import ModelInput

    by_id = {m.id: m for m in get_builtin_provider("zai").models}
    assert ModelInput.IMAGE not in by_id["glm-5.3"].input
    assert ModelInput.IMAGE in by_id["glm-5.3-flash"].input


def test_factory_has_the_provider():
    """`test_factory_covers_all_enabled_providers` fails loudly if an enabled
    manifest has no runtime factory — this keeps the failure local and named."""
    from navig.agent.llm_providers import _PROVIDER_MAP

    assert "zai" in _PROVIDER_MAP, "zai missing from _PROVIDER_MAP"
    assert _PROVIDER_MAP["zai"].name == "zai"


def test_env_key_discovery_knows_the_provider():
    from navig.providers.source_scan import PROVIDER_ENV_KEYS, provider_env_vars

    assert "zai" in PROVIDER_ENV_KEYS
    assert "ZAI_API_KEY" in provider_env_vars("zai")
