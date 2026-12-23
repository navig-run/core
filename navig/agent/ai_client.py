"""
NAVIG AI Client - Wrapper for AI API calls

Provides a unified interface for AI/LLM calls with:
- Hybrid 3-tier routing (small / big / coder_big)
- Pluggable providers per model slot (Ollama, OpenRouter, OpenAI, llama.cpp)
- Automatic fallback (small → big/coder_big) with quality check
- Telemetry logging for every routed request
- User tier overrides (/big, /small, /coder)
- Backward-compatible: single-provider mode when routing disabled
"""

import asyncio
import logging
import os
import re
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Lazy import for aiohttp
aiohttp = None


@dataclass
class AIMessage:
    role: str  # 'system', 'user', 'assistant'
    content: str

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


# Provider wordings for "your prompt does not fit". There is no shared error type across
# OpenAI / Anthropic / Ollama / LM Studio / the local bridge — each raises its own class
# with its own sentence — so the text is the only portable signal. Deliberately narrow:
# a false positive silently drops conversation history, which is worse than one more
# failed call, so only phrasings that unambiguously mean "too long" are listed.
_CONTEXT_OVERFLOW_MARKERS = (
    "context length",
    "context_length",
    "context window",
    "context_window",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "reduce the length of the messages",
    "input is too long",
)

# "exceeds the maximum" alone also matches a bad PARAMETER ("max_tokens exceeds the
# maximum of 4096"), and trimming history cannot fix that. Only count it when the
# thing exceeding is the context / input / prompt / token count. `\b` keeps
# `max_tokens` and `max_completion_tokens` out; the lookbehind keeps "max tokens" out.
_EXCEEDS_MAXIMUM_RE = re.compile(
    r"\b(?:context|input|prompt|(?<!max )tokens?)\b[^.]{0,40}?exceeds the maximum"
)


def is_context_overflow(exc: BaseException) -> bool:
    """Does this failure mean the prompt was too big to send?"""
    text = f"{exc}".lower()
    if any(marker in text for marker in _CONTEXT_OVERFLOW_MARKERS):
        return True
    return _EXCEEDS_MAXIMUM_RE.search(text) is not None


class AIClient:
    """
    AI client for NAVIG that uses the existing providers system.

    Uses settings from ~/.navig/config.yaml:
    - openrouter_api_key
    - ai_model_preference[]
    - airllm_model_path (for local inference)
    - airllm_compression

    Prioritizes:
    1. OpenRouter if API key is set
    2. AirLLM for local inference if configured
    3. Falls back to pattern matching
    """

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        provider: str = "auto",  # 'auto', 'openrouter', 'openai', 'airllm', 'local'
        base_url: str | None = None,
    ):
        # Load from NAVIG config first
        self._load_navig_config()

        # Override with explicit params if provided
        self.api_key = api_key or self._navig_api_key
        self.model = model or self._navig_model
        self.provider = provider
        self.base_url = base_url

        # Determine best provider if auto
        if provider == "auto":
            self.provider = self._detect_best_provider()

        self._session = None
        self._fallback_manager = None

        # Model router (hybrid 3-tier routing)
        self._model_router = None
        self._init_model_router()

    def _init_model_router(self):
        """Initialize hybrid model router from config."""
        try:
            from navig.agent.model_router import HybridRouter
            from navig.config import get_config_manager

            config = get_config_manager()
            self._model_router = HybridRouter.from_config(
                config.global_config, default_model=self.model
            )
            if self._model_router.is_active:
                summary = self._model_router.status_summary()
                models = summary.get("models", {})
                logger.info(
                    "Hybrid router active: mode=%s | small=%s/%s | big=%s/%s | coder=%s/%s",
                    summary.get("mode", "?"),
                    models.get("small", {}).get("provider", "?"),
                    models.get("small", {}).get("model", "?"),
                    models.get("big", {}).get("provider", "?"),
                    models.get("big", {}).get("model", "?"),
                    models.get("coder_big", {}).get("provider", "?"),
                    models.get("coder_big", {}).get("model", "?"),
                )
        except Exception as e:
            logger.warning("Model router not initialized: %s", e)
            self._model_router = None

    @property
    def model_router(self):
        """Access the model router (may be None if not configured)."""
        return self._model_router

    def _load_navig_config(self):
        """Load API keys and model preferences from NAVIG config."""
        self._navig_api_key = None
        self._navig_model = "google/gemini-2.5-flash"
        self._airllm_config = None

        try:
            from navig.config import get_config_manager

            config = get_config_manager()

            # Try vault first (updates last_used_at for auditing)
            api_key = None
            try:
                from navig.vault import get_vault

                vault = get_vault()
                # `get_secret(label)` takes ONE argument; this passed three, so it raised
                # TypeError into the handler below and a key stored with
                # `navig vault add openrouter` was never read (the same defect the
                # github_models reader below already fixed). get_api_key is the reader
                # for a provider's key.
                api_key = (vault.get_api_key("openrouter", caller="ai_client") or "").strip() or None
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

            # Fall back to config
            if not api_key:
                api_key = config.global_config.get("openrouter_api_key", "")
            if api_key and api_key.strip():
                self._navig_api_key = api_key.strip()

            # Get model preference
            models = config.global_config.get("ai_model_preference", [])

            # Handle JSON string format
            if isinstance(models, str):
                try:
                    import json

                    models = json.loads(models)
                except Exception:
                    models = [models]  # Treat as single model string

            if models and isinstance(models, list) and len(models) > 0:
                self._navig_model = models[0]

            # Get AirLLM config
            airllm_model = config.global_config.get("airllm_model_path")
            airllm_compression = config.global_config.get("airllm_compression")
            if airllm_model:
                self._airllm_config = {
                    "model_path": airllm_model,
                    "compression": airllm_compression,
                }

        except Exception:
            # Fall back to env vars
            self._navig_api_key = os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENAI_API_KEY")

    def _detect_best_provider(self) -> str:
        """Detect the best available provider.

        Priority: mcp_bridge → github_models → openrouter → airllm → local → none
        """
        # ⓪ MCP Bridge — VS Code Copilot via MCP WebSocket (preferred)
        mcp_bridge_url = self._get_bridge_mcp_url()
        if mcp_bridge_url:
            try:
                import socket
                from urllib.parse import urlparse

                from navig.providers.bridge_grid_reader import (
                    BRIDGE_DEFAULT_PORT as _BDP,
                )

                parsed = urlparse(
                    mcp_bridge_url.replace("ws://", "http://").replace("wss://", "https://")
                )
                host = parsed.hostname or "127.0.0.1"
                port = parsed.port or _BDP
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.settimeout(1.0)
                    result = sock.connect_ex((host, port))
                if result == 0:
                    return "mcp_bridge"
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        # ① GitHub Models — free tier, needs GITHUB_TOKEN
        gh_token = self._get_github_models_token()
        if gh_token:
            return "github_models"

        # ③ OpenRouter if API key is set
        if self._navig_api_key:
            return "openrouter"

        # Check for AirLLM
        if self._airllm_config:
            try:
                from navig.providers import is_airllm_available

                if is_airllm_available():
                    return "airllm"
            except ImportError:
                pass  # optional dependency not installed; feature disabled

        # Check for Ollama/local
        try:
            import socket

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                result = sock.connect_ex(("localhost", 11434))
            if result == 0:
                return "local"
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        # ── Generic sweep: check all registry providers for available keys ──
        found = self._detect_provider_from_registry()
        if found:
            return found

        # Default to pattern matching (no LLM available)
        return "none"

    # Explicit probe order for the registry sweep so that provider detection is
    # deterministic even when multiple API keys are available simultaneously.
    _PROVIDER_DETECTION_PRECEDENCE = [
        "xai",
        "anthropic",
        "google",
        "groq",
        "cerebras",
        "mistral",
        "nvidia",
        "kilocode",
        "qwen",
        "blockrun",
    ]

    def _detect_provider_from_registry(self) -> str:
        """Probe all providers from the registry for available API keys.

        Returns the first provider (in ``_PROVIDER_DETECTION_PRECEDENCE`` order,
        then remaining registry entries) that has credentials available via env
        vars or vault, or empty string if none found.
        """
        _KNOWN_SKIP = frozenset(
            (
                "mcp_bridge",
                "openrouter",
                "openai",
                "airllm",
                "ollama",
                "llamacpp",
                "github_models",
            )
        )
        try:
            from navig.agent.model_router import _resolve_provider_api_key
            from navig.providers.registry import list_all_providers

            all_manifests = {m.id: m for m in list_all_providers()}

            # ① Check providers in explicit precedence order first.
            for pid in self._PROVIDER_DETECTION_PRECEDENCE:
                if pid in _KNOWN_SKIP:
                    continue
                manifest = all_manifests.get(pid)
                if manifest is None:
                    continue
                if not manifest.enabled:
                    continue  # skip opt-in / not-yet-wired providers
                if not getattr(manifest, "requires_key", True):
                    continue
                key = _resolve_provider_api_key(pid)
                if key:
                    # This is the default provider candidate. The hybrid
                    # router's small/big/coder slots may pin different
                    # providers per tier (see llm_router.resolve_llm and
                    # the fast-chat override). For "Hey" the chat path
                    # routes via xAI/Groq/Cerebras when available, NOT
                    # via this candidate.
                    logger.info("Default provider candidate: %s (chat may use a faster slot)", pid)
                    return pid

            # ② Fall through to remaining registry entries (alphabetic by insertion).
            seen = set(self._PROVIDER_DETECTION_PRECEDENCE) | _KNOWN_SKIP
            for pid, manifest in all_manifests.items():
                if pid in seen:
                    continue
                if not manifest.enabled:
                    continue  # skip opt-in / not-yet-wired providers
                if not getattr(manifest, "requires_key", True):
                    continue
                key = _resolve_provider_api_key(pid)
                if key:
                    # This is the default provider candidate. The hybrid
                    # router's small/big/coder slots may pin different
                    # providers per tier (see llm_router.resolve_llm and
                    # the fast-chat override). For "Hey" the chat path
                    # routes via xAI/Groq/Cerebras when available, NOT
                    # via this candidate.
                    logger.info("Default provider candidate: %s (chat may use a faster slot)", pid)
                    return pid
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical
        return ""

    def _get_bridge_mcp_url(self) -> str:
        """Read Bridge MCP WebSocket URL from bridge-grid.json, config, env, or default.

        Priority:
        1. bridge-grid.json live llm_port  (written by navig-bridge heartbeat)
        2. NAVIG_BRIDGE_MCP_URL env var
        3. bridge.mcp_url in ~/.navig/config.yaml
        4. Hardcoded default ws://127.0.0.1:42070
        """
        # ① Live port from navig-bridge heartbeat file (most reliable)
        try:
            from navig.providers.bridge_grid_reader import (
                BRIDGE_DEFAULT_PORT,
                get_llm_port,
            )

            live_port = get_llm_port()
            if live_port:
                return f"ws://127.0.0.1:{live_port}"
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        # ② Explicit env override
        env_url = os.getenv("NAVIG_BRIDGE_MCP_URL")
        if env_url:
            return env_url

        # ③ Config file
        try:
            from navig.config import get_config_manager

            cfg = get_config_manager().global_config or {}
            bridge_cfg = cfg.get("bridge", {})
            url = bridge_cfg.get("mcp_url")
            if url:
                return url
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        try:
            from navig.providers.bridge_grid_reader import BRIDGE_DEFAULT_PORT

            return f"ws://127.0.0.1:{BRIDGE_DEFAULT_PORT}"
        except Exception:
            return "ws://127.0.0.1:42070"

    def _get_bridge_token(self) -> str:
        """Read Bridge LLM bearer token from config or env."""
        env_tok = os.getenv("NAVIG_BRIDGE_LLM_TOKEN")
        if env_tok:
            return env_tok
        try:
            from navig.config import get_config_manager

            cfg = get_config_manager().global_config or {}
            return cfg.get("bridge", {}).get("token", "")
        except Exception:
            return ""

    def _get_github_models_token(self) -> str:
        """Read GitHub Models token from vault, config, or env."""
        # ① Environment variable
        token = os.getenv("GITHUB_TOKEN", "")
        if token:
            return token
        # ② Vault
        try:
            from navig.vault import get_vault

            vault = get_vault()
            # `Vault.get_secret(label)` takes ONE argument. This passed three plus a
            # `caller=` it has never defined, so it raised TypeError into the handler
            # below and the vault was never actually consulted. `Vault.get(provider,
            # profile_id=None, caller=…)` is the reader with this shape; the field name
            # is a key inside the credential's data, not a positional argument.
            cred = vault.get("github_models", caller="ai_client")
            if cred is not None:
                # The Telegram and deck key flows store every provider as
                # {"api_key": …}; read the same fields Vault.get_api_key does.
                data = cred.data
                val = str(
                    data.get("token") or data.get("api_key") or data.get("value") or ""
                ).strip()
                if val:
                    return val
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical
        # ③ Config file
        try:
            from navig.config import get_config_manager

            cfg = get_config_manager().global_config or {}
            return cfg.get("github_models", {}).get("token", "")
        except Exception:
            return ""

    def _get_fallback_manager(self):
        """Lazy-load the fallback manager for multi-provider support."""
        if self._fallback_manager is None:
            try:
                from navig.providers import FallbackManager

                self._fallback_manager = FallbackManager()
            except ImportError as exc:
                # Optional provider dependency missing, OR a provider module that fails to
                # import. Log it (don't bare-pass) so a keyed-but-unusable provider is
                # diagnosable under --debug; chat() then raises a message naming this failure
                # rather than the generic "no provider" text.
                logger.debug("provider system (FallbackManager) unavailable: %s", exc)
        return self._fallback_manager

    def _trim_messages_for_retry(self, messages: list, keep_recent: int = 4) -> list:
        """Keep system message + last keep_recent messages to reduce context on retry."""
        if not messages:
            return messages
        system = [m for m in messages if m.get("role") == "system"]
        non_system = [m for m in messages if m.get("role") != "system"]
        return system[:1] + non_system[-keep_recent:]

    async def _get_session(self):
        global aiohttp
        if aiohttp is None:
            import aiohttp as _aiohttp

            aiohttp = _aiohttp

        if self._session is None:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self):
        if self._session:
            await self._session.close()
            self._session = None

    async def chat(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 2048,
        model: str | None = None,
    ) -> str:
        """
        Send chat completion request.

        Args:
            messages: Chat messages in OpenAI format.
            temperature: Sampling temperature.
            max_tokens: Maximum tokens to generate.
            model: Optional model override (used by router).
        """

        # Try using the full provider system first
        if self.provider in (
            "openrouter",
            "openai",
            "airllm",
            "mcp_bridge",
            "github_models",
        ):
            fallback_mgr = self._get_fallback_manager()
            if fallback_mgr:
                try:
                    return await self._chat_with_providers(
                        fallback_mgr, messages, temperature, max_tokens
                    )
                except Exception:
                    if self.provider == "airllm":
                        # AirLLM error - try direct
                        return await self._chat_airllm(messages, temperature, max_tokens)

        # Direct API call for OpenRouter/OpenAI
        if self.provider in ("openrouter", "openai") and self.api_key:
            return await self._chat_api(messages, temperature, max_tokens)

        # AirLLM local inference
        if self.provider == "airllm":
            return await self._chat_airllm(messages, temperature, max_tokens)

        # Ollama/local
        if self.provider == "local":
            return await self._chat_local(messages, temperature, max_tokens, model=model)

        # MCP Bridge — VS Code Copilot via MCP WebSocket (preferred)
        if self.provider == "mcp_bridge":
            return await self._chat_mcp_bridge(messages, temperature, max_tokens, model=model)

        # GitHub Models — free tier via GitHub PAT
        if self.provider == "github_models":
            return await self._chat_github_models(messages, temperature, max_tokens, model=model)

        # Registry providers (xai, anthropic, google, groq, cerebras, mistral, …) are
        # selected by `_detect_provider_from_registry` but have no direct branch above.
        # Route them through the full provider system (FallbackManager), which resolves
        # the key from env/vault via the registry — otherwise a detected-and-keyed
        # provider would spuriously report "No AI provider available".
        if self.provider != "none":
            fallback_mgr = self._get_fallback_manager()
            if fallback_mgr:
                return await self._chat_with_providers(
                    fallback_mgr, messages, temperature, max_tokens
                )
            # Provider was detected (a key is present) but the provider system could not
            # be loaded — surface *that* rather than telling the user to configure a
            # provider they already configured.
            raise RuntimeError(
                f"Provider '{self.provider}' was selected but the provider system "
                "(navig.providers.FallbackManager) could not be loaded — check the optional "
                "provider dependency is installed."
            )

        # No provider available
        raise RuntimeError(
            "No AI provider available. Set openrouter_api_key in ~/.navig/config.yaml, "
            "GITHUB_TOKEN for GitHub Models, or configure AirLLM for local inference."
        )

    async def chat_routed(
        self,
        messages: list[dict[str, str]],
        user_message: str = "",
        temperature: float = 0.7,
        max_tokens: int = 2048,
        tier_override: str = "",
    ) -> str:
        """
        Chat with automatic hybrid model routing.

        Routes to the best tier (small / big / coder_big) based on message
        content, then dispatches to the correct provider (local Ollama,
        remote OpenRouter, etc.)

        Falls back to standard ``chat()`` if routing is not configured.

        Args:
            tier_override: "small", "big", "coder_big" — skip rules.
        """
        from navig.agent.model_router import FALLBACK_NOTE, RoutingTelemetry

        router = self._model_router
        msg_text = user_message or self._extract_user_message(messages)
        telemetry = RoutingTelemetry(user_override=tier_override)

        # No router or not active → plain chat
        if not router or not router.is_active:
            return await self.chat(messages, temperature, max_tokens)

        # ── Routing decision ──
        t0 = time.monotonic()
        if router.cfg.mode == "router_llm_json":
            decision = await router.route_async(
                msg_text,
                tier_override=tier_override,
                chat_fn=self._chat_local_with_model,
            )
        else:
            decision = router.route(msg_text, tier_override=tier_override)

        telemetry.selected_tier = decision.tier
        telemetry.routing_reason = decision.reason
        telemetry.provider = decision.provider
        telemetry.model = decision.model
        telemetry.max_tokens_used = decision.max_tokens

        logger.info(
            "Route: tier=%s provider=%s model=%s reason=%s",
            decision.tier,
            decision.provider,
            decision.model,
            decision.reason,
        )

        # ── Execute via provider ──
        try:
            response_text = await self._execute_routed(messages, decision, temperature)
        except Exception as exc:
            # A context-window overflow is the one failure the plain retry below CANNOT
            # recover from: it re-sends the identical oversized payload and gets the
            # identical rejection. `_trim_messages_for_retry` existed for exactly this and
            # was called by nothing, so every over-long conversation failed twice and
            # reported the second failure. Trim only here — the quality fallback further
            # down is not a size problem, and dropping history there would silently
            # discard context the model needs to answer better.
            if is_context_overflow(exc):
                # The retry goes to the DEFAULT model, not the routed one — its window may
                # well hold the full conversation. Try it whole first; trim only when the
                # default model overflows too.
                try:
                    return await self.chat(messages, temperature, max_tokens)
                except Exception as default_exc:
                    if not is_context_overflow(default_exc):
                        raise
                    trimmed = self._trim_messages_for_retry(messages)
                    logger.warning(
                        "Routed and default calls exceeded the context window (%s) — "
                        "retrying with %d of %d messages",
                        default_exc,
                        len(trimmed),
                        len(messages),
                    )
                    return await self.chat(trimmed, temperature, max_tokens)
            logger.error("Routed call failed (%s), falling back to default chat", exc)
            return await self.chat(messages, temperature, max_tokens)

        # ── Fallback ──
        if router.should_fallback(response_text, decision):
            fb_decision = router.fallback_decision(decision, msg_text)
            logger.info(
                "Fallback: %s → %s (%s/%s)",
                decision.tier,
                fb_decision.tier,
                fb_decision.provider,
                fb_decision.model,
            )
            telemetry.fallback_occurred = True
            telemetry.fallback_reason = f"{decision.tier}_low_quality"

            # Prepend retry note to system message
            fb_messages = list(messages)
            if fb_messages and fb_messages[0].get("role") == "system":
                fb_messages[0] = {
                    "role": "system",
                    "content": fb_messages[0]["content"] + "\n\n" + FALLBACK_NOTE,
                }
            else:
                fb_messages.insert(0, {"role": "system", "content": FALLBACK_NOTE})

            try:
                response_text = await self._execute_routed(fb_messages, fb_decision, temperature)
                telemetry.selected_tier = fb_decision.tier
                telemetry.provider = fb_decision.provider
                telemetry.model = fb_decision.model
            except Exception as exc:
                logger.error("Fallback call failed (%s)", exc)

        telemetry.latency_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "Telemetry: tier=%s provider=%s model=%s latency=%dms fallback=%s",
            telemetry.selected_tier,
            telemetry.provider,
            telemetry.model,
            telemetry.latency_ms,
            telemetry.fallback_occurred,
        )

        return response_text

    async def _execute_routed(
        self,
        messages: list[dict[str, str]],
        decision,
        temperature: float,
    ) -> str:
        """
        Execute a routed LLM call.

        If the router has a provider pool (HybridRouter.call), use it.
        Otherwise fall back to the appropriate provider via self.chat().
        """
        router = self._model_router

        # Try HybridRouter.call() (uses llm_providers)
        try:
            resp = await router.call(messages, decision)
            return resp.content
        except Exception as e:
            # An overflow is a property of the payload, not the transport: the direct
            # paths below would hide it behind their own (e.g. local connection) failure,
            # and `chat_routed` could then never reach its overflow handling.
            if is_context_overflow(e):
                raise
            logger.debug("HybridRouter.call failed (%s), trying direct-provider path", e)

        # Direct-provider fallback: route to appropriate provider-specific method
        provider = decision.provider or self.provider
        if provider == "github_models":
            return await self._chat_github_models(
                messages,
                temperature=decision.temperature,
                max_tokens=decision.max_tokens,
                model=decision.model,
            )
        elif provider in ("openrouter", "openai"):
            return await self._chat_api(
                messages,
                temperature=decision.temperature,
                max_tokens=decision.max_tokens,
            )
        elif provider == "mcp_bridge":
            # Map routing tier to purpose hint for navig-bridge model selection
            tier = getattr(decision, "tier", "")
            purpose_map = {
                "small": "small_talk",
                "big": "big_tasks",
                "coder_big": "coding",
            }
            purpose = purpose_map.get(tier, "")
            return await self._chat_mcp_bridge(
                messages,
                temperature=decision.temperature,
                max_tokens=decision.max_tokens,
                model=decision.model,
                purpose=purpose or None,
            )
        # Default: try local (Ollama)
        return await self._chat_local(
            messages,
            temperature=decision.temperature,
            max_tokens=decision.max_tokens,
            model=decision.model,
        )

    async def _chat_local_with_model(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.7,
        max_tokens: int = 200,
        model: str | None = None,
    ) -> str:
        """Convenience wrapper used by the LLM-based router."""
        return await self._chat_local(messages, temperature, max_tokens, model=model)

    @staticmethod
    def _extract_user_message(messages: list[dict[str, str]]) -> str:
        """Extract the last user message from the messages list."""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return msg.get("content", "")
        return ""

    async def _chat_with_providers(
        self,
        fallback_mgr,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Use the full provider system with fallback."""
        from navig.providers import CompletionRequest, Message

        # Convert messages
        provider_messages = [Message(role=m["role"], content=m["content"]) for m in messages]

        request = CompletionRequest(
            messages=provider_messages,
            model=self.model,
            temperature=temperature,
            max_tokens=max_tokens,
        )

        # Run with fallback
        result = await fallback_mgr.run_with_fallback(request)
        return result.response.content

    async def _chat_api(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Direct API call to OpenRouter/OpenAI."""
        session = await self._get_session()

        if self.provider == "openrouter":
            base_url = self.base_url or "https://openrouter.ai/api/v1"
        else:
            base_url = self.base_url or "https://api.openai.com/v1"

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

        if self.provider == "openrouter":
            headers["HTTP-Referer"] = "https://navig.run"
            headers["X-Title"] = "NAVIG Autonomous Agent"

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        # gpt-5 / o-series reject `temperature` and `max_tokens` on api.openai.com.
        from navig.providers.clients import _sanitize_openai_body

        payload = _sanitize_openai_body(payload, provider_name=self.provider)

        try:
            async with session.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=120, connect=10),
            ) as response:
                if response.status == 429:
                    # Rate-limited: honour Retry-After and retry once
                    retry_after_raw = response.headers.get("Retry-After", "1")
                    try:
                        retry_after = int(str(retry_after_raw).strip())
                    except (TypeError, ValueError):
                        retry_after = 1
                    retry_after = max(0, retry_after)
                    await asyncio.sleep(retry_after)
                    async with session.post(
                        f"{base_url}/chat/completions",
                        headers=headers,
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=120, connect=10),
                    ) as retry_response:
                        if retry_response.status != 200:
                            error_text = await retry_response.text()
                            raise RuntimeError(
                                f"AI API error ({retry_response.status}): {error_text}"
                            )
                        data = await retry_response.json()
                        return data["choices"][0]["message"]["content"]

                if response.status != 200:
                    error_text = await response.text()
                    raise RuntimeError(f"AI API error ({response.status}): {error_text}")

                data = await response.json()
                return data["choices"][0]["message"]["content"]

        except Exception as e:
            raise RuntimeError(f"AI request failed: {e}") from e

    async def _chat_airllm(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
    ) -> str:
        """Use AirLLM for local inference."""
        try:
            from navig.providers import CompletionRequest, Message
            from navig.providers.airllm import AirLLMConfig, create_airllm_client

            # Create config from NAVIG settings
            config = AirLLMConfig(
                model_path=self._airllm_config.get("model_path"),
                compression=self._airllm_config.get("compression"),
            )

            # `AirLLMClient` inherits `BaseProviderClient.__init__(config: ProviderConfig, …)`,
            # so `config` is required — this call omitted it and could only raise. The
            # factory builds the ProviderConfig (falling back to a minimal one) and is the
            # construction path the rest of the tree uses.
            client = create_airllm_client(airllm_config=config)

            # Convert messages
            provider_messages = [Message(role=m["role"], content=m["content"]) for m in messages]

            request = CompletionRequest(
                messages=provider_messages,
                model=config.model_path,
                temperature=temperature,
                max_tokens=max_tokens,
            )

            result = await client.complete(request)
            return result.content

        except Exception as e:
            raise RuntimeError(f"AirLLM inference failed: {e}") from e

    async def _chat_mcp_bridge(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        model: str | None = None,
        purpose: str | None = None,
    ) -> str:
        """Route through the navig-bridge MCP (VS Code Copilot via MCP WebSocket).

        Args:
            purpose: Task purpose hint (coding/small_talk/big_tasks/summarize/research).
                     When set, navig-bridge picks the optimal Copilot model automatically.
        """
        from navig.agent.llm_providers import McpBridgeProvider

        mcp_url = self._get_bridge_mcp_url()
        mcp_token = self._get_bridge_token()

        provider = McpBridgeProvider(base_url=mcp_url, api_key=mcp_token)
        try:
            resp = await provider.chat(
                model=model or "",
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                purpose=purpose,
            )
            return resp.content
        finally:
            await provider.close()

    async def _chat_github_models(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        model: str | None = None,
    ) -> str:
        """Route through GitHub Models (Azure AI Inference)."""
        from navig.agent.llm_providers import GitHubModelsProvider

        token = self._get_github_models_token()
        provider = GitHubModelsProvider(api_key=token)
        try:
            resp = await provider.chat(
                model=model or "gpt-4o",
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            return resp.content
        finally:
            await provider.close()

    async def _chat_local(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        model: str | None = None,
    ) -> str:
        """Use local Ollama or LM Studio."""
        session = await self._get_session()

        base_url = self.base_url or "http://localhost:11434/v1"

        payload = {
            "model": model or self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        try:
            async with session.post(
                f"{base_url}/chat/completions",
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=120, connect=10),
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise RuntimeError(f"Local AI error ({response.status}): {error_text}")

                data = await response.json()
                return data["choices"][0]["message"]["content"]

        except Exception as e:
            raise RuntimeError(f"Local AI request failed: {e}") from e

    async def complete(self, prompt: str, system_prompt: str | None = None, **kwargs) -> str:
        """Simple completion with optional system prompt."""
        messages = []

        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})

        messages.append({"role": "user", "content": prompt})

        return await self.chat(messages, **kwargs)

    def is_available(self) -> bool:
        """Check if any AI provider is available."""
        return self.provider != "none"

    def re_detect_provider(self) -> str:
        """
        Re-run provider detection.  Called when network conditions change
        (e.g. reverse SSH tunnel established, VS Code opened).
        Returns the newly selected provider name.
        """
        old = self.provider
        self.provider = self._detect_best_provider()
        if self.provider != old:
            logger.info("Provider re-detected: %s → %s", old, self.provider)
        return self.provider


# Singleton instance
_default_client: AIClient | None = None
_default_client_lock = threading.Lock()


def get_ai_client() -> AIClient:
    """Get or create default AI client (thread-safe)."""
    global _default_client
    if _default_client is None:
        with _default_client_lock:
            if _default_client is None:
                _default_client = AIClient()
    return _default_client


async def close_default_ai_client() -> None:
    """Close and clear the module-level default AI client singleton."""
    global _default_client
    with _default_client_lock:
        client = _default_client
        _default_client = None
    if client is None:
        return
    await client.close()


def reset_default_ai_client(*, close_session: bool = False) -> None:
    """Reset the default AI client singleton.

    When ``close_session`` is True, this function tries to close any open
    aiohttp session held by the singleton in a synchronous-safe way.
    """
    global _default_client
    with _default_client_lock:
        client = _default_client
        _default_client = None

    if not close_session or client is None:
        return

    try:
        asyncio.run(client.close())
    except RuntimeError as exc:
        message = str(exc)
        if "asyncio.run() cannot be called from a running event loop" not in message:
            logger.debug("Could not close default AI client session during reset: %s", exc)
            return

        close_error: Exception | None = None
        done = threading.Event()

        def _close_in_thread() -> None:
            nonlocal close_error
            try:
                asyncio.run(client.close())
            except Exception as thread_exc:  # noqa: BLE001
                close_error = thread_exc
            finally:
                done.set()

        thread = threading.Thread(
            target=_close_in_thread,
            name="navig-ai-client-reset",
            daemon=True,
        )
        thread.start()
        done.wait(timeout=5.0)
        if close_error is not None:
            logger.debug(
                "Could not close default AI client session during threaded reset: %s",
                close_error,
            )


async def quick_chat(message: str, system: str | None = None) -> str:
    """Quick one-shot chat."""
    client = get_ai_client()
    return await client.complete(message, system_prompt=system)
