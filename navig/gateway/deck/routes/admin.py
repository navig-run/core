"""Admin-section handlers for the Deck API.

Exposes read-only endpoints that feed the Onyx-ported admin pages in
navig-deck.  All data is sourced from:
  - navig.llm.routing.router.WELL_KNOWN_* registries  (providers)
  - navig.mcp_manager.MCPManager                  (MCP servers)
  - navig.config.get_config_manager()             (admin settings)

Routes registered in navig.gateway.deck.__init__.register_deck_routes():
  GET /api/deck/admin/llm-providers
  GET /api/deck/admin/search-providers
  GET /api/deck/admin/image-providers
  GET /api/deck/admin/voice-providers
  GET /api/deck/admin/mcp-servers
  GET /api/deck/admin/settings
  GET /api/deck/admin/agents
  GET /api/deck/admin/connectors
  GET /api/deck/admin/document-sets
  GET /api/deck/admin/service-accounts
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

try:
    from aiohttp import web
except ImportError:
    web = None

if TYPE_CHECKING:
    pass  # aiohttp types only used at runtime

from navig.core.coerce import coerce_bool

logger = logging.getLogger(__name__)

# ── Provider icon map (cosmetic — not stored in WELL_KNOWN_*) ─────────────────

_LLM_ICONS: dict[str, str] = {
    "openai": "🟢",
    "anthropic": "🟠",
    "vertex_ai": "🔵",
    "bedrock": "🟡",
    "azure": "🔷",
    "litellm_proxy": "🔁",
    "ollama": "🦙",
    "openrouter": "🔀",
    "lm_studio": "🖥️",
    "bifrost": "🌉",
    "openai_compat": "🔌",
    "custom": "⚙️",
}

_SEARCH_ICONS: dict[str, str] = {
    "exa": "✖️",
    "serper": "🔵",
    "brave": "🦁",
    "google_pse": "🔍",
    "searxng": "🔎",
}

_CRAWLER_ICONS: dict[str, str] = {
    "navig_crawler": "⚙️",
    "firecrawl": "🔥",
    "exa": "✖️",
}

_IMAGE_ICONS: dict[str, str] = {
    "openai": "🟢",
    "azure": "🔷",
    "vertex_ai": "🔵",
}

_VOICE_ICONS: dict[str, str] = {
    "openai": "🟢",
    "azure": "🔷",
    "elevenlabs": "⏸️",
}


# ── Helpers ────────────────────────────────────────────────────────────────────


def _global_config(cm: object) -> dict:
    """The live global config dict.

    Every loader below used to read ``cm.get_config() if hasattr(cm, "get_config")
    else {}`` — but ``ConfigManager`` has no ``get_config``, so the guard always took
    the ``{}`` branch: ``agents.custom``/``agents.enabled``, connectors, document sets,
    service accounts and every admin setting were never read, and a value saved via
    ``POST /api/deck/admin/settings`` (which writes through ``cm.set``) never read back.
    """
    cfg = cm.get_global_config()  # type: ignore[attr-defined]
    return cfg if isinstance(cfg, dict) else {}


def _load_llm_providers() -> list[dict]:
    try:
        from navig.llm.routing.router import WELL_KNOWN_LLM_PROVIDERS

        result = []
        for key, meta in WELL_KNOWN_LLM_PROVIDERS.items():
            result.append(
                {
                    "key": key,
                    "icon": _LLM_ICONS.get(key, "🤖"),
                    "label": meta.get("name", key),
                    "subtitle": meta.get("company", ""),
                    "type": meta.get("type", "cloud"),
                    "action": "Set Up" if key == "custom" else "Connect",
                }
            )
        return result
    except Exception as exc:
        logger.warning("admin: failed to load LLM providers: %s", exc)
        return []


def _load_search_providers() -> dict:
    try:
        from navig.llm.routing.router import WELL_KNOWN_CRAWLERS, WELL_KNOWN_SEARCH_PROVIDERS

        search = []
        for key, meta in WELL_KNOWN_SEARCH_PROVIDERS.items():
            search.append(
                {
                    "key": key,
                    "icon": _SEARCH_ICONS.get(key, "🔍"),
                    "label": meta.get("name", key),
                    "subtitle": meta.get("subtitle", ""),
                    "requires_api_key": meta.get("requires_api_key", "true") == "true",
                    "noToggle": False,
                }
            )

        crawlers = []
        for key, meta in WELL_KNOWN_CRAWLERS.items():
            built_in = meta.get("built_in", "false") == "true"
            crawlers.append(
                {
                    "key": key,
                    "icon": _CRAWLER_ICONS.get(key, "🕷️"),
                    "label": meta.get("name", key),
                    "subtitle": "",
                    "requires_api_key": meta.get("requires_api_key", "true") == "true",
                    "built_in": built_in,
                    "noToggle": built_in,
                }
            )

        return {"search": search, "crawlers": crawlers}
    except Exception as exc:
        logger.warning("admin: failed to load search providers: %s", exc)
        return {"search": [], "crawlers": []}


def _load_image_providers() -> list[dict]:
    try:
        from navig.llm.routing.router import WELL_KNOWN_IMAGE_PROVIDERS

        result = []
        vendor_names = {
            "openai": "OpenAI",
            "azure": "Azure OpenAI",
            "vertex_ai": "Google Cloud Vertex AI",
        }
        for vendor_key, models in WELL_KNOWN_IMAGE_PROVIDERS.items():
            result.append(
                {
                    "vendor_key": vendor_key,
                    "vendor_name": vendor_names.get(vendor_key, vendor_key),
                    "icon": _IMAGE_ICONS.get(vendor_key, "🖼️"),
                    "models": [
                        {
                            "key": m.get("id", ""),
                            "label": m.get("title", ""),
                            "description": m.get("description", ""),
                        }
                        for m in models
                    ],
                }
            )
        return result
    except Exception as exc:
        logger.warning("admin: failed to load image providers: %s", exc)
        return []


def _load_voice_providers() -> dict:
    try:
        from navig.llm.routing.router import WELL_KNOWN_VOICE_PROVIDERS

        def _enrich(items: list[dict]) -> list[dict]:
            out = []
            for item in items:
                provider = item.get("provider", "")
                out.append(
                    {
                        "key": item.get("id", ""),
                        "icon": _VOICE_ICONS.get(provider, "🎙️"),
                        "label": item.get("label", ""),
                        "subtitle": item.get("subtitle", ""),
                        "provider": provider,
                    }
                )
            return out

        return {
            "stt": _enrich(WELL_KNOWN_VOICE_PROVIDERS.get("stt", [])),  # type: ignore[arg-type]
            "tts": _enrich(WELL_KNOWN_VOICE_PROVIDERS.get("tts", [])),  # type: ignore[arg-type]
        }
    except Exception as exc:
        logger.warning("admin: failed to load voice providers: %s", exc)
        return {"stt": [], "tts": []}


def _load_mcp_servers(live_clients: dict | None = None) -> list[dict]:
    """``~/.navig/mcp/servers.json`` entries (the ``navig mcp`` CLI's store).

    ``running`` comes from the LIVE gateway's client manager when one is passed. It used
    to be ``MCPManager().is_running()`` on a manager built for this request — whose
    ``process`` is always ``None`` — so every server read "not running", always. When
    the live state is unknowable (no gateway) it is ``None``, never a confident False.
    ``subtitle``/``command`` read ``s.config``: ``MCPServer`` has no such attributes,
    so the old ``hasattr`` guards returned "" for every row.
    """
    try:
        from navig.mcp_manager import MCPManager

        mgr = MCPManager()
        # list_servers() is the real API; mgr.list() never existed, so this raised
        # AttributeError into the handler below and the admin page showed no MCP
        # servers at all — with only a log line to say so.
        servers = mgr.list_servers()

        def _running(name: str) -> bool | None:
            if live_clients is None:
                return None
            client = live_clients.get(name)
            return bool(client is not None and getattr(client, "is_connected", False))

        return [
            {
                "key": s.name,
                "label": s.name,
                "subtitle": str(s.config.get("description") or s.config.get("package") or ""),
                "enabled": s.is_enabled(),
                "running": _running(s.name),
                "command": str(s.config.get("command") or ""),
            }
            for s in servers
        ]
    except Exception as exc:
        logger.warning("admin: failed to load MCP servers: %s", exc)
        return []


def _load_admin_settings() -> dict:
    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
        cfg = _global_config(cm)
        code_cfg = cfg.get("code_interpreter", {}) if isinstance(cfg, dict) else {}
        chat_cfg = cfg.get("chat", {}) if isinstance(cfg, dict) else {}
        index_cfg = cfg.get("index", {}) if isinstance(cfg, dict) else {}
        return {
            "code_interpreter": {
                "python_enabled": coerce_bool(code_cfg.get("python_enabled"), default=True),
                "node_enabled": coerce_bool(code_cfg.get("node_enabled"), default=False),
                "network_enabled": coerce_bool(code_cfg.get("network_enabled"), default=False),
                "timeout_seconds": int(code_cfg.get("timeout_seconds", 30)),
                "memory_mb": int(code_cfg.get("memory_mb", 512)),
            },
            "chat_preferences": {
                "verbosity": str(chat_cfg.get("verbosity", "standard")),
                "markdown": coerce_bool(chat_cfg.get("markdown"), default=True),
                "streaming": coerce_bool(chat_cfg.get("streaming"), default=True),
                "citations": str(chat_cfg.get("citations", "inline")),
                "context_messages": int(chat_cfg.get("context_messages", 20)),
            },
            "index": {
                "embedding_model": str(
                    index_cfg.get("embedding_model", "nomic-ai/nomic-embed-text-v1.5")
                ),
                "chunk_size": int(index_cfg.get("chunk_size", 512)),
                "chunk_overlap": int(index_cfg.get("chunk_overlap", 50)),
                "hybrid_search": coerce_bool(index_cfg.get("hybrid_search"), default=True),
                "reranking": coerce_bool(index_cfg.get("reranking"), default=False),
            },
        }
    except Exception as exc:
        logger.warning("admin: failed to load admin settings: %s", exc)
        return {
            "code_interpreter": {
                "python_enabled": True,
                "node_enabled": False,
                "network_enabled": False,
                "timeout_seconds": 30,
                "memory_mb": 512,
            },
            "chat_preferences": {
                "verbosity": "standard",
                "markdown": True,
                "streaming": True,
                "citations": "inline",
                "context_messages": 20,
            },
            "index": {
                "embedding_model": "nomic-ai/nomic-embed-text-v1.5",
                "chunk_size": 512,
                "chunk_overlap": 50,
                "hybrid_search": True,
                "reranking": False,
            },
        }


# ── Route handlers ─────────────────────────────────────────────────────────────


async def handle_deck_admin_llm_providers(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/llm-providers"""
    return web.json_response({"providers": _load_llm_providers()})


async def handle_deck_admin_search_providers(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/search-providers"""
    return web.json_response(_load_search_providers())


async def handle_deck_admin_image_providers(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/image-providers"""
    return web.json_response({"groups": _load_image_providers()})


async def handle_deck_admin_voice_providers(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/voice-providers"""
    return web.json_response(_load_voice_providers())


async def handle_deck_admin_mcp_servers(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/mcp-servers"""
    from navig.gateway.deck.routes.connectors import live_mcp_manager

    mgr = live_mcp_manager(request)
    live = dict(mgr.clients) if mgr is not None else None
    return web.json_response({"servers": _load_mcp_servers(live)})


async def handle_deck_admin_settings(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/settings"""
    return web.json_response(_load_admin_settings())


# ── Agents / connectors / document-sets / service-accounts ────────────────────

_BUILTIN_AGENTS: list[dict] = [
    {
        "key": "assistant",
        "icon": "🤖",
        "label": "navig-assistant",
        "subtitle": "General-purpose conversational agent",
        "builtin": True,
        "enabled": True,
    },
    {
        "key": "coder",
        "icon": "💻",
        "label": "navig-coder",
        "subtitle": "Code generation, review, and debugging",
        "builtin": True,
        "enabled": True,
    },
    {
        "key": "researcher",
        "icon": "🔍",
        "label": "navig-researcher",
        "subtitle": "Web-search-augmented research and summarization",
        "builtin": True,
        "enabled": True,
    },
    {
        "key": "planner",
        "icon": "📋",
        "label": "navig-planner",
        "subtitle": "Multi-step task decomposition and orchestration",
        "builtin": True,
        "enabled": False,
    },
]


def _load_agents() -> dict:
    """Return built-in agents plus any custom agents from config."""
    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
        cfg = _global_config(cm)
        custom_raw = cfg.get("agents", {}).get("custom", []) if isinstance(cfg, dict) else []
        enabled_keys: set[str] = set(
            cfg.get("agents", {}).get("enabled", []) if isinstance(cfg, dict) else []
        )

        builtin = [
            {**a, "enabled": a["key"] in enabled_keys if enabled_keys else a["enabled"]}
            for a in _BUILTIN_AGENTS
        ]
        custom = [
            {
                "key": c.get("key", c.get("name", "")),
                "icon": c.get("icon", "⚙️"),
                "label": c.get("name", c.get("key", "")),
                "subtitle": c.get("description", c.get("url", "")),
                "builtin": False,
                "enabled": coerce_bool(c.get("enabled"), default=True),
            }
            for c in (custom_raw if isinstance(custom_raw, list) else [])
        ]

        # Installed CC/NAVIG plugins' `agents/*.md` surface as custom agents.
        try:
            from navig.plugins.cc_agents import discover_plugin_agents

            existing = {a["key"] for a in custom}
            for a in discover_plugin_agents():
                if a["key"] not in existing:
                    custom.append(a)
                    existing.add(a["key"])
        except Exception as exc:  # noqa: BLE001 — plugin agents never break the roster
            logger.debug("admin: plugin agents skipped: %s", exc)

        return {"builtin": builtin, "custom": custom}
    except Exception as exc:
        logger.warning("admin: failed to load agents: %s", exc)
        return {"builtin": list(_BUILTIN_AGENTS), "custom": []}


def _load_connectors() -> list[dict]:
    """Return active connectors from config (empty list if none configured)."""
    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
        cfg = _global_config(cm)
        raw = cfg.get("connectors", []) if isinstance(cfg, dict) else []
        if not isinstance(raw, list):
            return []
        return [
            {
                "key": c.get("key", c.get("name", "")),
                "icon": c.get("icon", "🔗"),
                "name": c.get("name", c.get("key", "")),
                "kind": c.get("kind", ""),
                "status": c.get("status", "disconnected"),
                "last_sync": c.get("last_sync", ""),
            }
            for c in raw
        ]
    except Exception as exc:
        logger.warning("admin: failed to load connectors: %s", exc)
        return []


def _load_document_sets() -> list[dict]:
    """Return document sets from config (empty list if none configured)."""
    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
        cfg = _global_config(cm)
        raw = cfg.get("document_sets", []) if isinstance(cfg, dict) else []
        if not isinstance(raw, list):
            return []
        return [
            {
                "name": ds.get("name", ""),
                "icon": ds.get("icon", "📄"),
                "docs": int(ds.get("docs", 0)),
                "assignees": ds.get("assignees", ""),
                "color": ds.get("color", ""),
            }
            for ds in raw
        ]
    except Exception as exc:
        logger.warning("admin: failed to load document sets: %s", exc)
        return []


def _load_service_accounts() -> list[dict]:
    """Return service-account tokens from config/vault (empty list if none)."""
    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
        cfg = _global_config(cm)
        raw = cfg.get("service_accounts", []) if isinstance(cfg, dict) else []
        if not isinstance(raw, list):
            return []
        return [
            {
                "name": t.get("name", ""),
                "scopes": t.get("scopes", "read"),
                "created": t.get("created", ""),
                "last_used": t.get("last_used", ""),
            }
            for t in raw
        ]
    except Exception as exc:
        logger.warning("admin: failed to load service accounts: %s", exc)
        return []


async def handle_deck_admin_agents(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/agents"""
    return web.json_response(_load_agents())


async def handle_deck_admin_connectors(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/connectors"""
    return web.json_response({"connectors": _load_connectors()})


async def handle_deck_admin_document_sets(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/document-sets"""
    return web.json_response({"sets": _load_document_sets()})


async def handle_deck_admin_service_accounts(request: "web.Request") -> "web.Response":
    """GET /api/deck/admin/service-accounts"""
    return web.json_response({"tokens": _load_service_accounts()})


# ---------------------------------------------------------------------------
# Writable settings schemas
# POST /api/deck/admin/settings
# ---------------------------------------------------------------------------

_CODE_INTERP_BOOL: frozenset[str] = frozenset({"python_enabled", "node_enabled", "network_enabled"})
_CODE_INTERP_INT: frozenset[str] = frozenset({"timeout_seconds", "memory_mb"})

_CHAT_BOOL: frozenset[str] = frozenset({"markdown", "streaming"})
_CHAT_STR: frozenset[str] = frozenset({"verbosity", "citations"})
_CHAT_INT: frozenset[str] = frozenset({"context_messages"})

_INDEX_BOOL: frozenset[str] = frozenset({"hybrid_search", "reranking"})
_INDEX_STR: frozenset[str] = frozenset({"embedding_model"})
_INDEX_INT: frozenset[str] = frozenset({"chunk_size", "chunk_overlap"})


async def handle_deck_admin_settings_update(request: "web.Request") -> "web.Response":
    """POST /api/deck/admin/settings — partial-patch admin settings groups."""
    try:
        body: dict = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response(
            {"ok": False, "error": "body must be a JSON object"}, status=400
        )

    try:
        from navig.config import get_config_manager

        cm = get_config_manager()
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"config unavailable: {exc}"}, status=503)

    updated: list[str] = []
    errors: list[str] = []

    def _write(section: str, key: str, value: object) -> None:
        try:
            cm.set(f"{section}.{key}", value)
            updated.append(f"{section}.{key}")
        except Exception as exc:
            errors.append(f"{section}.{key}: {exc}")

    def _validate_group(
        section: str,
        patch: dict,
        bool_keys: frozenset[str],
        str_keys: frozenset[str],
        int_keys: frozenset[str],
    ) -> None:
        for key, value in patch.items():
            if key in bool_keys:
                if not isinstance(value, bool):
                    errors.append(f"{section}.{key}: expected boolean")
                else:
                    _write(section, key, value)
            elif key in str_keys:
                if not isinstance(value, str):
                    errors.append(f"{section}.{key}: expected string")
                else:
                    _write(section, key, value)
            elif key in int_keys:
                # bool is an int subclass: without the explicit check JSON `true`
                # would be stored as 1 despite the "expected number" contract.
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    errors.append(f"{section}.{key}: expected number")
                else:
                    _write(section, key, int(value))
            else:
                # Previously `# else: silently skip unknown keys`. A patch naming only
                # keys this server does not know then returned HTTP 200 with
                # `{"ok": true, "updated": []}` — indistinguishable from a successful
                # save. One typo (`hybrid_serch`) or one key renamed in a later
                # version and the caller is told the setting was stored.
                #
                # Counting it as an error is the whole fix: the `errors and not
                # updated` check below already turns "nothing landed" into a 400.
                known = sorted(bool_keys | str_keys | int_keys)
                errors.append(
                    f"{section}.{key}: unknown setting (known: {', '.join(known)})"
                )

    # Top-level shape: a misspelled group ({"indx": …}) or a non-object value for a
    # known one ({"index": 5}) previously slipped past every group guard below, left
    # `errors` empty and answered 200 ok/complete with nothing saved — the same
    # silent-save the unknown-KEY branch above exists to kill.
    _groups = ("code_interpreter", "chat_preferences", "index")
    for group in body:
        if group not in _groups:
            errors.append(f"unknown group '{group}' (known: {', '.join(_groups)})")
    for group in _groups:
        if group in body and not isinstance(body[group], dict):
            errors.append(f"{group}: expected an object")

    if "code_interpreter" in body and isinstance(body["code_interpreter"], dict):
        _validate_group(
            "code_interpreter", body["code_interpreter"],
            _CODE_INTERP_BOOL, frozenset(), _CODE_INTERP_INT,
        )

    if "chat_preferences" in body and isinstance(body["chat_preferences"], dict):
        _validate_group(
            "chat", body["chat_preferences"],
            _CHAT_BOOL, _CHAT_STR, _CHAT_INT,
        )

    if "index" in body and isinstance(body["index"], dict):
        _validate_group(
            "index", body["index"],
            _INDEX_BOOL, _INDEX_STR, _INDEX_INT,
        )

    if errors and not updated:
        return web.json_response({"ok": False, "errors": errors}, status=400)

    return web.json_response({
        "ok": True,
        # `ok` means "not every key was rejected" (a 400 covers that); `complete`
        # means "no key in a handled group was rejected". Neither promises a write:
        # an empty group, an empty body, or a top-level group this server does not
        # handle (ignored, not an error) all return ok/complete with `updated: []` —
        # read `updated` for what landed. A partial patch (two keys valid, one
        # rejected) is still a 200, the valid writes really happened, but `complete`
        # is false. Same split as `navig backup export`.
        "complete": not errors,
        "updated": updated,
        "errors": errors,
        "settings": _load_admin_settings(),
    })
