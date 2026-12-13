"""
NAVIG AI Providers - Type Definitions and Configuration Schema

Based on standard model provider architecture, adapted for Python.
Supports multiple AI providers with unified interface.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

from navig.providers._local_defaults import ollama_base_url

# Standard maximum output token limit shared by many modern LLMs.
# Individual models with different capacities should override this explicitly.
_STANDARD_MAX_OUTPUT_TOKENS: int = 8192
# Compact maximum output token limit used by older/constrained models.
_COMPACT_MAX_OUTPUT_TOKENS: int = 4096
# Extended output limit for newer large-context models (GPT-4o series).
_LARGE_MAX_OUTPUT_TOKENS: int = 16384


class ModelApi(str, Enum):
    """Supported API types for different providers."""

    OPENAI_COMPLETIONS = "openai-completions"
    OPENAI_RESPONSES = "openai-responses"
    ANTHROPIC_MESSAGES = "anthropic-messages"
    GOOGLE_GENERATIVE_AI = "google-generative-ai"


class AuthMode(str, Enum):
    """Authentication modes for providers."""

    API_KEY = "api-key"
    OAUTH = "oauth"
    TOKEN = "token"


class ModelInput(str, Enum):
    """Supported input modalities."""

    TEXT = "text"
    IMAGE = "image"


@dataclass
class ModelCost:
    """Cost configuration per 1M tokens (in USD * 1000 for precision)."""

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "input": self.input,
            "output": self.output,
            "cacheRead": self.cache_read,
            "cacheWrite": self.cache_write,
        }


@dataclass
class ModelCompatConfig:
    """Model compatibility settings."""

    supports_store: bool = False
    supports_developer_role: bool = True
    supports_reasoning_effort: bool = False
    max_tokens_field: Literal["max_completion_tokens", "max_tokens"] = "max_tokens"


@dataclass
class ModelDefinition:
    """Definition of a model within a provider."""

    id: str
    name: str
    api: ModelApi | None = None
    reasoning: bool = False
    input: list[ModelInput] = field(default_factory=lambda: [ModelInput.TEXT])
    cost: ModelCost = field(default_factory=ModelCost)
    context_window: int = 128000
    max_tokens: int = _STANDARD_MAX_OUTPUT_TOKENS
    headers: dict[str, str] = field(default_factory=dict)
    compat: ModelCompatConfig | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "api": self.api.value if self.api else None,
            "reasoning": self.reasoning,
            "input": [i.value for i in self.input],
            "cost": self.cost.to_dict(),
            "contextWindow": self.context_window,
            "maxTokens": self.max_tokens,
            "headers": self.headers,
        }


@dataclass
class ProviderConfig:
    """Configuration for a single AI provider."""

    name: str
    base_url: str
    api_key: str | None = None  # Can be literal key or env var name
    auth: AuthMode = AuthMode.API_KEY
    api: ModelApi = ModelApi.OPENAI_COMPLETIONS
    headers: dict[str, str] = field(default_factory=dict)
    auth_header: bool = True  # Whether to send Authorization header
    models: list[ModelDefinition] = field(default_factory=list)
    enabled: bool = True
    priority: int = 100  # Lower = higher priority for fallback

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "baseUrl": self.base_url,
            "apiKey": self.api_key,
            "auth": self.auth.value,
            "api": self.api.value,
            "headers": self.headers,
            "authHeader": self.auth_header,
            "models": [m.to_dict() for m in self.models],
            "enabled": self.enabled,
            "priority": self.priority,
        }


@dataclass
class ProvidersConfig:
    """Top-level providers configuration."""

    mode: Literal["merge", "replace"] = "merge"
    default_provider: str | None = None
    default_model: str | None = None
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    fallback_order: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "defaultProvider": self.default_provider,
            "defaultModel": self.default_model,
            "providers": {k: v.to_dict() for k, v in self.providers.items()},
            "fallbackOrder": self.fallback_order,
        }


# ============================================================================
# Auth Profile Types (for credential storage)
# ============================================================================


@dataclass
class ApiKeyCredential:
    """Static API key credential."""

    provider: str
    key: str
    email: str | None = None
    type: str = field(default="api_key", init=False)


@dataclass
class TokenCredential:
    """Static bearer token credential."""

    provider: str
    token: str
    expires: int | None = None  # ms since epoch
    email: str | None = None
    type: str = field(default="token", init=False)


@dataclass
class OAuthCredential:
    """OAuth credential with refresh capability."""

    provider: str
    access_token: str
    refresh_token: str | None = None
    expires_at: int | None = None  # ms since epoch
    client_id: str | None = None
    email: str | None = None
    type: str = field(default="oauth", init=False)


AuthProfileCredential = ApiKeyCredential | TokenCredential | OAuthCredential


@dataclass
class ProfileUsageStats:
    """Usage statistics for a profile."""

    last_used: int | None = None
    cooldown_until: int | None = None
    error_count: int = 0
    last_failure_at: int | None = None
    failure_reason: str | None = None


@dataclass
class AuthProfileStore:
    """Storage for authentication profiles."""

    version: int = 1
    profiles: dict[str, AuthProfileCredential] = field(default_factory=dict)
    order: dict[str, list[str]] = field(default_factory=dict)  # provider -> profile IDs
    last_good: dict[str, str] = field(default_factory=dict)  # provider -> last successful profile
    usage_stats: dict[str, ProfileUsageStats] = field(default_factory=dict)


# ============================================================================
# Built-in Provider Definitions
# ============================================================================

BUILTIN_PROVIDERS: dict[str, ProviderConfig] = {
    "google": ProviderConfig(
        name="google",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api=ModelApi.OPENAI_COMPLETIONS,
        auth_header=True,
        models=[
            ModelDefinition(
                id="gemini-2.5-flash",
                name="Gemini 2.5 Flash",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=1000000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="gemini-2.5-pro",
                name="Gemini 2.5 Pro",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=2000000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=30,
    ),
    "openai": ProviderConfig(
        name="openai",
        base_url="https://api.openai.com/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        models=[
            ModelDefinition(
                id="gpt-4o",
                name="GPT-4o",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=128000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=2.5, output=10, cache_read=1.25, cache_write=2.5),
            ),
            ModelDefinition(
                id="gpt-4o-mini",
                name="GPT-4o Mini",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=128000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.15, output=0.6, cache_read=0.075, cache_write=0.15),
            ),
            # "gpt-3.5-turbo" removed 2026-10-25 — 404 (deprecated).
        ],
        priority=10,
    ),
    "anthropic": ProviderConfig(
        name="anthropic",
        base_url="https://api.anthropic.com",
        api=ModelApi.ANTHROPIC_MESSAGES,
        models=[
            ModelDefinition(
                id="claude-opus-4-8",
                name="Claude Opus 4.8",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=1000000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=5, output=25, cache_read=0.5, cache_write=6.25),
            ),
            ModelDefinition(
                id="claude-sonnet-4-6",
                name="Claude Sonnet 4.6",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=1000000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=3, output=15, cache_read=0.3, cache_write=3.75),
            ),
            ModelDefinition(
                id="claude-haiku-4-5",
                name="Claude Haiku 4.5",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=200000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=1, output=5, cache_read=0.1, cache_write=1.25),
            ),
        ],
        priority=20,
    ),
    "openrouter": ProviderConfig(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        headers={"HTTP-Referer": "https://navig.run", "X-Title": "NAVIG"},
        models=[
            ModelDefinition(
                id="openai/gpt-4o",
                name="GPT-4o (OpenRouter)",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=128000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="meta-llama/llama-3.3-70b-instruct",
                name="Llama 3.3 70B (OpenRouter)",
                context_window=128000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="deepseek/deepseek-chat",
                name="DeepSeek Chat (OpenRouter)",
                context_window=64000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
            # Xiaomi MiMo (audited live 2026-10-13 — see registry.py)
            ModelDefinition(
                id="xiaomi/mimo-v2.6-flash",
                name="MiMo V2.6 Flash (OpenRouter)",
                input=[ModelInput.TEXT],
                context_window=1050000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.14, output=0.28, cache_read=0.0028),
            ),
            ModelDefinition(
                id="xiaomi/mimo-v2.6-pro",
                name="MiMo V2.6 Pro (OpenRouter)",
                input=[ModelInput.TEXT],
                context_window=1050000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.435, output=0.87, cache_read=0.0036),
            ),
            ModelDefinition(
                id="xiaomi/mimo-v2.6-pro-ultraspeed",
                name="MiMo V2.6 Pro UltraSpeed (OpenRouter)",
                input=[ModelInput.TEXT],
                context_window=1048000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=4.35, output=8.7, cache_read=0.036),
            ),
        ],
        priority=30,
    ),
    # Official Xiaomi endpoint — Anthropic-shape path (/anthropic/v1/messages).
    # Audited live 2026-10-13 (see registry.py); prices equal OpenRouter's
    # pass-through, so the direct route buys latency stability, not discount.
    "mimo": ProviderConfig(
        name="mimo",
        base_url="https://api.xiaomimimo.com/anthropic",
        api=ModelApi.ANTHROPIC_MESSAGES,
        models=[
            ModelDefinition(
                id="mimo-v2.6-flash",
                name="MiMo V2.6 Flash",
                input=[ModelInput.TEXT],
                context_window=1050000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.14, output=0.28, cache_read=0.0028),
            ),
            ModelDefinition(
                id="mimo-v2.6-pro",
                name="MiMo V2.6 Pro",
                input=[ModelInput.TEXT],
                context_window=1050000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.435, output=0.87, cache_read=0.0036),
            ),
            ModelDefinition(
                id="mimo-v2.6-pro-ultraspeed",
                name="MiMo V2.6 Pro UltraSpeed",
                input=[ModelInput.TEXT],
                context_window=1048000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=4.35, output=8.7, cache_read=0.036),
            ),
        ],
        priority=35,
    ),
    # DeepSeek — OpenAI shape at the host root, and an Anthropic-shape path at
    # /anthropic for Claude-Code-shaped clients (same key). Ids, limits and
    # prices from api-docs.deepseek.com/quick_start/pricing (read 2026-10-18):
    # `deepseek-flash` (V4.1, vision) and `deepseek-v4-pro` (V4, no vision),
    # 1M context, 384K max output. The legacy `deepseek-chat` / `deepseek-r1`
    # names are retired and now served by Flash, so they are NOT listed here.
    #
    # Prices are the OFF-PEAK rate. DeepSeek doubles them 01:00-04:00 and
    # 06:00-10:00 UTC on weekdays (roughly a fifth of the week); the meter holds
    # one number, and the base rate is the closer average.
    "deepseek": ProviderConfig(
        name="deepseek",
        base_url="https://api.deepseek.com",
        api=ModelApi.OPENAI_COMPLETIONS,
        models=[
            ModelDefinition(
                id="deepseek-flash",
                name="DeepSeek Flash (V4.1)",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                reasoning=True,
                context_window=1000000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.15, output=0.6, cache_read=0.003),
            ),
            ModelDefinition(
                id="deepseek-v4-pro",
                name="DeepSeek V4 Pro",
                input=[ModelInput.TEXT],
                reasoning=True,
                context_window=1000000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.66, output=1.98, cache_read=0.022),
            ),
        ],
        priority=40,
    ),
    # Official Z.AI (Zhipu) endpoint — the GLM Coding Plan, OpenAI shape.
    # Endpoints, from z.ai's own docs (docs.z.ai/devpack/quick-start):
    #   Anthropic Messages     https://api.z.ai/api/anthropic
    #   OpenAI Chat Completions https://api.z.ai/api/coding/paas/v4
    #   OpenAI Responses       https://api.z.ai/api/v1
    # This entry takes the Chat-Completions coding route so ONE key serves both a
    # Coding Plan subscription and the standard model API. An Anthropic-shape
    # client (Claude Code, NAVIG's ANTHROPIC_MESSAGES driver) points at the
    # /anthropic base instead — same key.
    #
    # Prices are z.ai's published USD list per 1M tokens
    # (docs.z.ai/guides/overview/pricing): GLM-5.3 $1.4/$4.4 (cached $0.26),
    # GLM-5.3-Flash $0.15/$0.50 (cached $0.03), FlashX $0.37/$1.25.
    #
    # Context is declared CONSERVATIVELY at 200k. z.ai advertises 1M on the
    # Coding Plan via a `[1m]` model suffix; that has NOT been audited live here,
    # and under-declaring costs early compaction while over-declaring costs a
    # 400 on a long turn. Raise it only after a live call proves it.
    "zai": ProviderConfig(
        name="zai",
        base_url="https://api.z.ai/api/coding/paas/v4",
        api=ModelApi.OPENAI_COMPLETIONS,
        models=[
            # models[0] is BOTH the credential probe and the routing
            # substitution default, so the headline model leads.
            ModelDefinition(
                id="glm-5.3",
                name="GLM-5.3",
                input=[ModelInput.TEXT],
                reasoning=True,
                context_window=200000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=1.4, output=4.4, cache_read=0.26),
            ),
            ModelDefinition(
                id="glm-5.3-flash",
                name="GLM-5.3 Flash",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                reasoning=True,
                context_window=200000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.15, output=0.5, cache_read=0.03),
            ),
            ModelDefinition(
                id="glm-5.3-flashx",
                name="GLM-5.3 FlashX",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                reasoning=True,
                context_window=200000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0.37, output=1.25, cache_read=0.075),
            ),
        ],
        priority=45,
    ),
    "ollama": ProviderConfig(
        name="ollama",
        base_url=f"{ollama_base_url()}/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        auth_header=False,  # Ollama doesn't need auth
        models=[],  # Discovered dynamically
        priority=50,
    ),
    "groq": ProviderConfig(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        # Both previous rows (llama-3.3-70b-versatile, mixtral-8x7b-32768) were
        # DEAD when called on 2026-09-26 — and the first was also the credential
        # probe and the substitution default. These two answered.
        models=[
            ModelDefinition(
                id="openai/gpt-oss-120b",
                name="GPT-OSS 120B (Groq)",
                context_window=131072,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="openai/gpt-oss-20b",
                name="GPT-OSS 20B (Groq)",
                context_window=131072,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=40,
    ),
    "airllm": ProviderConfig(
        name="airllm",
        base_url="local://airllm",  # Local inference, no URL needed
        api=ModelApi.OPENAI_COMPLETIONS,
        auth_header=False,  # No authentication needed for local models
        models=[
            # Suggested models - users can specify any HuggingFace model
            ModelDefinition(
                id="meta-llama/Llama-3.3-70B-Instruct",
                name="Llama 3.3 70B (AirLLM)",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0, output=0),  # Free (local)
            ),
            ModelDefinition(
                id="Qwen/Qwen2.5-72B-Instruct",
                name="Qwen 2.5 72B (AirLLM)",
                context_window=32768,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0, output=0),
            ),
            ModelDefinition(
                id="deepseek-ai/deepseek-coder-33b-instruct",
                name="DeepSeek Coder 33B (AirLLM)",
                context_window=16384,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
                cost=ModelCost(input=0, output=0),
            ),
        ],
        priority=60,  # Lower priority than cloud providers by default
    ),
    "nvidia": ProviderConfig(
        name="nvidia",
        base_url="https://integrate.api.nvidia.com/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        # meta/llama-3.3-70b-instruct led this list until 2026-09-19; NVIDIA
        # retired it 2026-08-26 (HTTP 410) and every probe kept sending it.
        # nemotron-3-super-120b-a12b led until 2026-10-21 (404, now in
        # RETIRED_MODELS); the live sibling leads now.
        models=[
            ModelDefinition(
                id="nvidia/nemotron-3.5-lightning-30b-a3b",
                name="Nemotron 3.5 Lightning 30B",
                context_window=131072,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=35,
    ),
    "xai": ProviderConfig(
        name="xai",
        base_url="https://api.x.ai/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        # grok-2-1212 / grok-2-vision-1212 were retired 2025-09-15 and sat here
        # as the first rows until 2026-09-19 — every credential probe sent them.
        # These three answered a 1-token call on that date (see the registry
        # manifest, which is the audited list; this table only adds metadata).
        models=[
            ModelDefinition(
                id="grok-4.6",
                name="Grok 4.6",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=256000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="grok-3",
                name="Grok 3",
                context_window=131072,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="grok-3-mini",
                name="Grok 3 Mini",
                reasoning=True,
                context_window=131072,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=35,
    ),
    "mistral": ProviderConfig(
        name="mistral",
        base_url="https://api.mistral.ai/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        enabled=False,  # Opt-in; no default key source
        models=[
            ModelDefinition(
                id="mistral-large-latest",
                name="Mistral Large",
                context_window=131072,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="codestral-latest",
                name="Codestral",
                context_window=262144,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=45,
    ),
    "cerebras": ProviderConfig(
        name="cerebras",
        base_url="https://api.cerebras.ai/v1",
        api=ModelApi.OPENAI_COMPLETIONS,
        enabled=False,  # Opt-in
        models=[
            ModelDefinition(
                id="llama3.1-70b",
                name="Llama 3.1 70B (Cerebras)",
                context_window=128000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=45,
    ),
    # GitHub Models — Azure-hosted, free tier on a GitHub token. The model ids are
    # the ones ``navig.providers.registry`` offers and ``GitHubModelsProvider``
    # sends verbatim; cost stays at the free-tier default. Kept LAST so the
    # by-model provider inference in ``fallback.py`` (a scan in dict order)
    # resolves a shared id like ``gpt-4o`` to its native provider first.
    "github_models": ProviderConfig(
        name="github_models",
        base_url="https://models.inference.ai.azure.com",
        auth=AuthMode.TOKEN,
        api=ModelApi.OPENAI_COMPLETIONS,
        models=[
            ModelDefinition(
                id="gpt-4.1",
                name="GPT-4.1",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=1047576,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="gpt-4.1-mini",
                name="GPT-4.1 Mini",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=1047576,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="gpt-4o",
                name="GPT-4o",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=128000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="gpt-4o-mini",
                name="GPT-4o Mini",
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=128000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="o4-mini",
                name="o4-mini",
                reasoning=True,
                input=[ModelInput.TEXT, ModelInput.IMAGE],
                context_window=200000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="o3-mini",
                name="o3-mini",
                reasoning=True,
                context_window=200000,
                max_tokens=_LARGE_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="phi-4",
                name="Phi-4",
                context_window=16384,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="phi-4-mini",
                name="Phi-4 Mini",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="phi-3.5-mini-instruct",
                name="Phi-3.5 Mini Instruct",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="meta-llama-3.1-405b-instruct",
                name="Llama 3.1 405B Instruct",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="meta-llama-3.1-70b-instruct",
                name="Llama 3.1 70B Instruct",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="mistral-large-2411",
                name="Mistral Large 24.11",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="mistral-small-2503",
                name="Mistral Small 25.03",
                context_window=128000,
                max_tokens=_COMPACT_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="deepseek-r1",
                name="DeepSeek-R1",
                reasoning=True,
                context_window=128000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
            ModelDefinition(
                id="deepseek-v3-0324",
                name="DeepSeek-V3 03.24",
                context_window=128000,
                max_tokens=_STANDARD_MAX_OUTPUT_TOKENS,
            ),
        ],
        priority=25,
    ),
}


# Environment variable mapping for providers
# Kept in sync with navig.providers.registry.ALL_PROVIDERS[*].env_vars
PROVIDER_ENV_VARS: dict[str, list[str]] = {
    "openai": ["OPENAI_API_KEY"],
    "anthropic": ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"],
    "openrouter": ["OPENROUTER_API_KEY"],
    "groq": ["GROQ_API_KEY"],
    "google": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "mistral": ["MISTRAL_API_KEY"],
    "xai": ["XAI_API_KEY", "GROK_KEY"],
    "cerebras": ["CEREBRAS_API_KEY"],
    "nvidia": ["NVIDIA_API_KEY", "NIM_API_KEY"],
    "github_models": ["GITHUB_TOKEN", "GH_TOKEN"],
    "github": ["GITHUB_TOKEN", "GH_TOKEN"],
    "github_copilot": ["GITHUB_COPILOT_TOKEN"],
    "kilocode": ["KILOCODE_API_KEY"],
    "qwen": ["QWEN_API_KEY"],
    "blockrun": ["BLOCKRUN_WALLET_KEY"],
    # Local providers: no API key; env var indicates config path where applicable
    "airllm": ["AIRLLM_MODEL_PATH"],
}

# ─────────────────────────────────────────────────────────────────────────────
# Accessors
# ─────────────────────────────────────────────────────────────────────────────


def builtin_provider_configs() -> list[ProviderConfig]:
    """
    Return all built-in ``ProviderConfig`` entries as an ordered list.

    Preferred over accessing ``BUILTIN_PROVIDERS`` directly so callers
    receive a consistent, iterable snapshot rather than a raw dict.
    Providers with ``enabled=False`` are included — filter at call site
    if needed.
    """
    return list(BUILTIN_PROVIDERS.values())
