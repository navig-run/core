"""
NAVIG Deck API — REST endpoints for the Telegram Mini App.

Splits logic into:
- auth: Middleware and initData validation
- routes.core: Status, settings, user mode
- routes.models: Model overrides and limits
- routes.llm_modes: Advanced LLM mode configuration
- routes.vault: Key vault endpoints
- routes.static_assets: Serving the local Deck SPA
"""

import logging
import sys
from typing import Any

try:
    from aiohttp import web
except ImportError:
    web = None

from navig.core.coerce import coerce_bool
from navig.gateway.deck.auth import configure_deck_auth, deck_auth_middleware
from navig.gateway.deck.routes import planner as _planner
from navig.gateway.deck.routes.admin import (
    handle_deck_admin_agents,
    handle_deck_admin_connectors,
    handle_deck_admin_document_sets,
    handle_deck_admin_image_providers,
    handle_deck_admin_llm_providers,
    handle_deck_admin_mcp_servers,
    handle_deck_admin_search_providers,
    handle_deck_admin_service_accounts,
    handle_deck_admin_settings,
    handle_deck_admin_settings_update,
    handle_deck_admin_voice_providers,
)
from navig.gateway.deck.routes.app_settings import (
    handle_deck_app_settings_get,
    handle_deck_app_settings_post,
)
from navig.gateway.deck.routes.apps import (
    handle_deck_apps_calendar,
    handle_deck_apps_devops,
    handle_deck_apps_finance,
    handle_deck_apps_goals,
    handle_deck_apps_goals_milestone,
    handle_deck_apps_habits_toggle,
    handle_deck_apps_health,
    handle_deck_apps_knowledge_add,
    handle_deck_apps_knowledge_get,
    handle_deck_apps_life,
    handle_deck_apps_passport,
    handle_deck_apps_plans,
    handle_deck_apps_reminders_add,
    handle_deck_apps_reminders_delete,
    handle_deck_apps_reminders_get,
    handle_deck_apps_tasks_add,
    handle_deck_apps_tasks_get,
    handle_deck_apps_tasks_toggle,
    handle_deck_apps_wallet,
    handle_deck_apps_wallet_send,
)
from navig.gateway.deck.routes.ask import handle_deck_ask
from navig.gateway.deck.routes.audio import (
    handle_deck_audio_get,
    handle_deck_audio_post,
)
from navig.gateway.deck.routes.batch import handle_deck_batch
from navig.gateway.deck.routes.board import (
    handle_board_briefing,
    handle_board_card_approve,
    handle_board_card_create,
    handle_board_card_delete,
    handle_board_card_move,
    handle_board_card_reject,
    handle_board_card_run,
    handle_board_card_update,
    handle_board_dep_add,
    handle_board_dep_remove,
    handle_board_get,
    handle_board_goal_create,
    handle_board_goal_delete,
    handle_board_goal_file,
    handle_board_goal_files,
    handle_board_goal_generate,
    handle_board_goal_run,
    handle_board_goal_update,
    handle_board_goal_view,
    handle_board_settings_get,
    handle_board_settings_post,
    handle_board_subtask_add,
    handle_board_subtask_delete,
    handle_board_subtask_update,
)
from navig.gateway.deck.routes.briefing import (
    handle_deck_briefing,
    handle_deck_briefing_regenerate,
)
from navig.gateway.deck.routes.browser_agent import handle_deck_browser_agent_turn
from navig.gateway.deck.routes.browser_view import (
    handle_deck_browser_view_clear,
    handle_deck_browser_view_register,
)
from navig.gateway.deck.routes.catalog import (
    handle_deck_bay,
    handle_deck_bay_acquire,
    handle_deck_catalog,
    handle_deck_catalog_install,
    handle_deck_space_activate,
    handle_deck_space_app_sections,
    handle_deck_space_apps,
    handle_deck_space_books,
    handle_deck_space_disable,
    handle_deck_space_enable,
    handle_deck_space_forget,
    handle_deck_space_info,
    handle_deck_space_linked_context,
    handle_deck_space_register,
    handle_deck_space_relations,
    handle_deck_space_relations_update,
    handle_deck_space_repath,
    handle_deck_spaces_scan,
)
from navig.gateway.deck.routes.cli import (
    handle_deck_cli_commands,
    handle_deck_cli_exec,
)
from navig.gateway.deck.routes.cloud import (
    handle_deck_cloud_enabled,
    handle_deck_cloud_restart,
    handle_deck_cloud_status,
)
from navig.gateway.deck.routes.connectors import (
    handle_deck_connectors_act,
    handle_deck_connectors_callback,
    handle_deck_connectors_catalog,
    handle_deck_connectors_connect,
    handle_deck_connectors_disconnect,
    handle_deck_connectors_fetch,
    handle_deck_connectors_health,
    handle_deck_connectors_list,
    handle_deck_connectors_oauth_callback,
    handle_deck_connectors_search,
    handle_deck_mcp_add,
    handle_deck_mcp_list,
    handle_deck_mcp_remove,
)
from navig.gateway.deck.routes.context import (
    handle_deck_context,
    handle_deck_context_files,
    handle_deck_spaces,
)
from navig.gateway.deck.routes.core import (
    handle_deck_mode,
    handle_deck_settings_get,
    handle_deck_settings_post,
    handle_deck_status,
)
from navig.gateway.deck.routes.customize import (
    handle_customize_agents,
    handle_customize_hooks,
    handle_customize_instruction_get,
    handle_customize_instruction_save,
    handle_customize_instructions,
    handle_customize_mcp,
    handle_customize_mcp_connect,
    handle_customize_mcp_disconnect,
    handle_customize_mcp_patch,
    handle_customize_overview,
    handle_customize_tool_patch,
    handle_customize_tools,
)
from navig.gateway.deck.routes.database import (
    handle_deck_db_hosts,
    handle_deck_db_list,
    handle_deck_db_query,
    handle_deck_db_tables,
)
from navig.gateway.deck.routes.decider import (
    handle_deck_decider_get,
    handle_deck_decider_guard,
    handle_deck_decider_set,
)
from navig.gateway.deck.routes.dock import handle_deck_dock_bridge, handle_deck_dock_pair
from navig.gateway.deck.routes.endpoints import (
    handle_deck_endpoints_list,
    handle_deck_endpoints_show,
)
from navig.gateway.deck.routes.formations import (
    handle_council_history,
    handle_council_run,
    handle_formation_active,
    handle_formation_detail,
    handle_formations_list,
)
from navig.gateway.deck.routes.hosts import handle_deck_hosts
from navig.gateway.deck.routes.inbox import (
    handle_deck_extract_mode_get,
    handle_deck_extract_mode_set,
    handle_deck_inbox_capture,
    handle_deck_inbox_list,
    handle_deck_inbox_process_all,
    handle_deck_inbox_promote,
    handle_deck_inbox_reroute,
    handle_deck_inbox_route,
    handle_deck_inbox_skip,
    handle_deck_inbox_upload,
    handle_deck_plan_context,
)
from navig.gateway.deck.routes.inbox_review import (
    handle_inbox_review_analyse,
    handle_inbox_review_approve,
    handle_inbox_review_item,
    handle_inbox_review_list,
    handle_inbox_review_reject,
    handle_inbox_review_requeue,
)
from navig.gateway.deck.routes.ledger import (
    handle_deck_ledger_undo,
    handle_deck_ledger_verify,
)
from navig.gateway.deck.routes.lenses import (
    handle_deck_lens_check_updates,
    handle_deck_lens_delete,
    handle_deck_lens_get,
    handle_deck_lens_patch,
    handle_deck_lens_review_get,
    handle_deck_lens_review_post,
    handle_deck_lens_reviews,
    handle_deck_lens_save,
    handle_deck_lenses,
    handle_deck_lenses_compiled,
    handle_deck_lenses_preview,
)
from navig.gateway.deck.routes.license import (
    handle_deck_license_paste,
    handle_deck_license_raw,
    handle_deck_license_status,
)
from navig.gateway.deck.routes.llm_fallbacks import (
    handle_deck_llm_fallbacks_get,
    handle_deck_llm_fallbacks_post,
)
from navig.gateway.deck.routes.llm_modes import (
    handle_deck_llm_modes_detect,
    handle_deck_llm_modes_get,
    handle_deck_llm_modes_update,
)
from navig.gateway.deck.routes.logs import (
    handle_deck_logs_sources,
    handle_deck_logs_tail,
)
from navig.gateway.deck.routes.media import (
    handle_deck_media_providers_get,
)
from navig.gateway.deck.routes.mesh import handle_mesh_peers, handle_mesh_scan
from navig.gateway.deck.routes.messages import (
    handle_deck_messages_contact_add,
    handle_deck_messages_contact_delete,
    handle_deck_messages_contact_update,
    handle_deck_messages_contacts,
    handle_deck_messages_send,
    handle_deck_messages_thread_detail,
    handle_deck_messages_threads_list,
)
from navig.gateway.deck.routes.models import (
    handle_deck_models,
    handle_deck_models_available,
    handle_deck_models_set,
)
from navig.gateway.deck.routes.modules import (
    handle_deck_modules,
    handle_deck_modules_toggle,
)
from navig.gateway.deck.routes.monitor import (
    handle_deck_monitor_all,
    handle_deck_monitor_cpu,
    handle_deck_monitor_disk,
    handle_deck_monitor_memory,
    handle_deck_monitor_ports,
    handle_deck_monitor_services,
    handle_deck_monitor_uptime,
    warm_monitor_cache,
)
from navig.gateway.deck.routes.nettools import (
    handle_deck_net_dns,
    handle_deck_net_server,
    handle_deck_net_ssl,
    handle_deck_net_weather,
    handle_deck_net_whois,
)
from navig.gateway.deck.routes.ops import (
    handle_deck_ops,
    handle_deck_ops_quick,
    handle_deck_ops_session,
    handle_deck_ops_toggle,
)
from navig.gateway.deck.routes.persona import (
    handle_deck_persona_get,
    handle_deck_persona_post,
)
from navig.gateway.deck.routes.plans import (
    handle_plans_doc_get,
    handle_plans_doc_save,
    handle_plans_generate,
    handle_plans_milestone_commit,
    handle_plans_milestone_rollback,
    handle_plans_phase_advance,
    handle_plans_phase_block,
    handle_plans_phase_complete,
    handle_plans_phase_unblock,
    handle_plans_state,
    handle_plans_toggle_task,
)
from navig.gateway.deck.routes.providers import (
    handle_deck_providers_claude_import,
    handle_deck_providers_claude_token,
    handle_deck_providers_connect,
    handle_deck_providers_default,
    handle_deck_providers_delete,
    handle_deck_providers_list,
    handle_deck_providers_models,
    handle_deck_providers_oauth_complete,
    handle_deck_providers_oauth_start,
)
from navig.gateway.deck.routes.remote import (
    handle_deck_remote_backup,
    handle_deck_remote_cat,
    handle_deck_remote_deploy,
    handle_deck_remote_deploy_status,
    handle_deck_remote_docker,
    handle_deck_remote_files,
    handle_deck_remote_host_test,
    handle_deck_remote_host_use,
    handle_deck_remote_hosts,
    handle_deck_remote_run,
)
from navig.gateway.deck.routes.requests import (
    handle_deck_requests_list,
    handle_deck_requests_next_action,
    handle_deck_requests_respond,
)
from navig.gateway.deck.routes.schedule import (
    # Aliased: this is the schedule-tab briefing (bound to /api/deck/schedule/briefing).
    # Without the alias it shadowed routes.briefing.handle_deck_briefing and hijacked
    # the canonical GET /api/deck/briefing.
    handle_deck_briefing as handle_deck_schedule_briefing,
)
from navig.gateway.deck.routes.schedule import (
    handle_deck_cron_delete,
    handle_deck_cron_disable,
    handle_deck_cron_enable,
    handle_deck_cron_run,
    handle_deck_cron_runs,
    handle_deck_cron_update,
    handle_deck_crons_create,
    handle_deck_crons_list,
    handle_deck_reminder_cancel,
    handle_deck_reminders_create,
    handle_deck_reminders_list,
    handle_deck_trigger_delete,
    handle_deck_trigger_disable,
    handle_deck_trigger_enable,
    handle_deck_trigger_fire,
    handle_deck_trigger_update,
    handle_deck_triggers_create,
    handle_deck_triggers_history,
    handle_deck_triggers_list,
)
from navig.gateway.deck.routes.services import (
    handle_deck_services_credentials_delete,
    handle_deck_services_credentials_save,
    handle_deck_services_list,
)
from navig.gateway.deck.routes.skill_distill import (
    handle_deck_ledger_recent,
    handle_deck_skill_distill,
)
from navig.gateway.deck.routes.skills import (
    handle_deck_skill_detail,
    handle_deck_skills,
)
from navig.gateway.deck.routes.social import (
    handle_deck_social_adapter_get,
    handle_deck_social_adapter_post,
    handle_deck_social_matrix_bridges_deploy,
    handle_deck_social_matrix_bridges_get,
    handle_deck_social_matrix_get,
    handle_deck_social_matrix_update,
    handle_deck_social_status,
    handle_deck_social_telegram_commands,
    handle_deck_social_telegram_extension_set,
    handle_deck_social_telegram_extensions,
    handle_deck_social_telegram_get,
    handle_deck_social_telegram_post,
)
from navig.gateway.deck.routes.static_assets import (
    _find_deck_static_dir,
    handle_deck_index,
)
from navig.gateway.deck.routes.store import (
    handle_deck_store,
    handle_deck_store_action,
)
from navig.gateway.deck.routes.vault import (
    handle_deck_vault_add,
    handle_deck_vault_delete,
    handle_deck_vault_export_svg,
    handle_deck_vault_list,
    handle_deck_vault_login_capture,
    handle_deck_vault_login_remove,
    handle_deck_vault_logins_discover,
    handle_deck_vault_logins_list,
    handle_deck_vault_references,
    handle_deck_vault_test,
    handle_deck_vault_toggle,
    handle_deck_whisper_install,
    handle_deck_whisper_install_status,
)
from navig.gateway.deck.routes.vision import (
    handle_deck_vision_get,
    handle_deck_vision_post,
)
from navig.gateway.deck.routes.webflows import (
    handle_deck_webflow_create,
    handle_deck_webflow_delete,
    handle_deck_webflow_export,
    handle_deck_webflow_get,
    handle_deck_webflow_secret,
    handle_deck_webflow_update,
    handle_deck_webflows,
)
from navig.gateway.deck.routes.wiki import (
    handle_memory_query,
    handle_wiki_page_get,
    handle_wiki_page_save,
    handle_wiki_pages,
    handle_wiki_search,
)

# BizOps + financial-connector routes (the `business_ops` tier) are provided by the
# private `navig-harbor` plugin via the `gateway:register_routes` hook — they are NOT
# imported in public core. (Public core ships only the seam; see register_deck_routes.)

logger = logging.getLogger(__name__)


def register_deck_routes(
    app: "web.Application",
    bot_token: str = "",
    allowed_users: Any = None,
    require_auth: bool = True,
    deck_cfg: dict[str, Any] | None = None,
):
    """
    Register all Deck API and static file routes on the gateway app.

    Args:
        app: aiohttp Application to mount routes on
        bot_token: Telegram bot token for initData HMAC validation
        allowed_users: List of Telegram user IDs allowed to access Deck
        require_auth: Whether to enforce user allowlist
        deck_cfg: Deck config dict (enabled, port, bind, static_dir, dev_mode, auth_max_age)
    """
    deck_cfg = deck_cfg or {}

    # Make any hook-firing inbox pipeline binary-aware (idempotent, best-effort).
    try:
        from navig.inbox.extract_hook import register_default_extract_hook

        register_default_extract_hook()
    except Exception:  # noqa: BLE001 — never block deck boot on this
        pass

    # Auto-generate api_key if missing AND persist it to ~/.navig/config.yaml
    # immediately. Without persistence, every restart minted a fresh key,
    # invalidating every Telegram/Deck binding the user had set up. The cost
    # of a single file write at startup is trivial compared to that breakage.
    def _persist_api_key(key: str, *, reason: str) -> bool:
        """Mutate the live deck_cfg + persist the key so restarts reuse it.

        deck_cfg is a reference into config_manager.global_config -- mutating it
        propagates to the rest of the boot path (CloudManager, etc.). Returns whether
        the config write succeeded; the caller reports a failure only once it knows
        whether the vault mirror holds the key (see ``_report_unpersisted``).
        """
        try:
            deck_cfg["api_key"] = key
        except Exception:  # noqa: BLE001
            pass
        try:
            from navig.core import Config
            _cfg = Config()
            _cfg.set("deck.api_key", key, scope="global")
            _cfg.save(scope="global")
            # Masked: this line lands in the log FILE, and the key is the whole public
            # deck's credential. `navig cloud key --reveal` prints it on demand.
            logger.info(
                "Deck API key %s and persisted to ~/.navig/config.yaml (%s). "
                "Subsequent restarts will reuse this key; see it with: navig cloud key --reveal",
                reason, _deck_key.mask(key),
            )
            return True
        except Exception as _persist_exc:  # noqa: BLE001
            # Read-only FS in a container? The key still works for this process.
            logger.warning("Could not persist deck.api_key: %s", _persist_exc)
            return False

    def _report_unpersisted(key: str, *, mirrored: bool) -> None:
        """Say what actually holds a key the config write could not save.

        The old message claimed the key "is mirrored in the vault" before backup() had
        run -- and backup() returns False with no vault or a locked one. With neither
        store holding it, the next start mints a NEW key, which re-identifies the
        install (new Lighthouse tenant), so that case records an incident for doctor.
        """
        if mirrored:
            logger.warning(
                "deck.api_key %s is not in config.yaml, but it is mirrored in the vault "
                "and will be restored on the next start.",
                _deck_key.mask(key),
            )
            return
        logger.error(
            "deck.api_key %s could NOT be saved to config.yaml NOR mirrored in the vault. "
            "It works for this session only; the next start will mint a different key "
            "and re-identify this install. Make ~/.navig/config.yaml writable or unlock "
            "the vault, then restart.",
            _deck_key.mask(key),
        )
        try:
            from navig.core import incidents

            incidents.record(incidents.DECK_KEY_UNPERSISTED, source="gateway")
        except Exception:  # noqa: BLE001 — never block boot on a health note
            pass

    # The deck's Bearer api_key is the ONLY auth for a publicly-reachable deck
    # (Lighthouse / Direct / tunnel). It must always be present AND strong, so:
    #   • missing  → RESTORE the mirrored key if we have one (a wiped config is not a
    #     fresh install!), else mint a 32-byte url-safe key and persist it.
    #   • weak     → a too-short key (< 16 chars) is brute-forceable; upgrade it
    #     to a strong one and WARN loudly (prints the new key to re-paste).
    # 16 chars is the floor; minted keys are ~43 chars after the `navig_` prefix.
    #
    # Why "restore" exists: deck.api_key is the install's IDENTITY — sha256(key) is the
    # Lighthouse tenant the edge routes to. Minting a replacement silently re-identifies
    # the whole install: the bot's mailbox moves and the edge keeps acking 202 for the
    # dead tenant, so nothing errors and every message is lost. A wiped config looks
    # EXACTLY like a first run from config alone, so we keep a recovery mirror in the
    # vault and prefer it over minting. See navig/cloud/deck_key.py.
    from navig.cloud import deck_key as _deck_key

    _MIN_API_KEY_LEN = 16
    _config_key = str(deck_cfg.get("api_key") or "").strip()
    api_key, _reason = _deck_key.resolve(_config_key, min_len=_MIN_API_KEY_LEN)

    if _reason == "restored":
        logger.warning(
            "deck.api_key was MISSING from config but a recovery mirror exists — the "
            "config was wiped, not freshly installed. Restoring the SAME key instead of "
            "minting a new one, which would have moved the Lighthouse tenant and "
            "silently killed the bot, the Mini App and every ingest URL."
        )
        if not _persist_api_key(api_key, reason="restored from the vault mirror"):
            # It came FROM the mirror, so the mirror holds it.
            _report_unpersisted(api_key, mirrored=True)
        _deck_key.note_restored("gateway")
    elif _reason == "generated":
        _persisted = _persist_api_key(api_key, reason="generated")
        _mirrored = _deck_key.backup(api_key)
        if not _persisted:
            _report_unpersisted(api_key, mirrored=_mirrored)
        # "generated" is ALSO how a wiped config with no vault mirror reaches here — in
        # which case this fresh mint silently re-identified a live install. Record it if
        # config still shows a prior key existed; a genuine first run is a no-op.
        try:
            from navig.core import Config as _Config

            _deck_key.note_generated(_Config().get, source="gateway")
        except Exception:  # noqa: BLE001 — never block boot on a health note
            pass
    elif _reason == "upgraded":
        logger.warning(
            "SECURITY: deck.api_key was too weak (%d chars < %d) — a public deck "
            "with a guessable key is a real risk. Upgrading to a strong key "
            "(old one, now invalid: %s). Re-paste the NEW key into any browser/Mini App "
            "deck you use; print it with: navig cloud key --reveal",
            len(_config_key), _MIN_API_KEY_LEN, _deck_key.mask(_config_key),
        )
        _persisted = _persist_api_key(api_key, reason="upgraded (was too weak)")
        # A deliberate rotation MUST overwrite the mirror, or the next wipe would
        # "recover" the weak key we just retired.
        _mirrored = _deck_key.backup(api_key)
        if not _persisted:
            _report_unpersisted(api_key, mirrored=_mirrored)
    else:
        # Healthy key. Mirror it opportunistically so installs that predate this
        # safety net become recoverable too (no-op once mirrored).
        _deck_key.backup(api_key)

    # Configure module-level auth
    configure_deck_auth(
        bot_token=bot_token,
        allowed_users=allowed_users or [],
        require_auth=require_auth,
        dev_mode=deck_cfg.get("dev_mode", False),
        auth_max_age=deck_cfg.get("auth_max_age", 86400),
        api_key=api_key,
        # Coerce with coerce_bool, never bool(): `navig config set` stores the
        # string "false", and bool("false") is True — that would defeat the toggle.
        telegram_only=coerce_bool(deck_cfg.get("telegram_only", False), default=False),
    )

    # Add auth middleware to the app.
    # Must be appended (not inserted at 0) so that the CORS middleware (already
    # at index 1) runs as the outermost wrapper.  CORS then post-processes the
    # 401/403 responses returned by deck_auth_middleware and adds the required
    # Access-Control-Allow-Origin headers before they reach the browser.
    if web:
        app.middlewares.append(deck_auth_middleware)

    # API routes
    if web:
        # Brain ownership (owner/role/lease + claim/release/takeover): a small, separate
        # module so the NAVIG OS Brain card and scripts read the SAME status document the
        # CLI prints — no second description of the truth.
        from navig.gateway.deck.routes.brain import register_brain_routes

        register_brain_routes(app)

        app.router.add_get("/api/deck/status", handle_deck_status)
        app.router.add_get("/api/deck/settings", handle_deck_settings_get)
        app.router.add_post("/api/deck/settings", handle_deck_settings_post)
        app.router.add_post("/api/deck/mode", handle_deck_mode)
        app.router.add_get("/api/deck/models", handle_deck_models)
        app.router.add_post("/api/deck/models", handle_deck_models_set)
        app.router.add_get("/api/deck/models/available", handle_deck_models_available)

        app.router.add_get("/api/deck/modules", handle_deck_modules)
        app.router.add_post("/api/deck/modules/toggle", handle_deck_modules_toggle)

        # Windows context menus (NAVIG OS › Settings › Developer › Windows context
        # menus). Mounted from its own module so this list does not grow another
        # eight lines; that module also restricts mutations to local callers.
        try:
            from navig.gateway.deck.routes.contextmenu import (
                register_contextmenu_routes,
            )

            register_contextmenu_routes(app)
        except Exception:  # noqa: BLE001 — a menu route must never block boot
            logger.warning("deck: context-menu routes unavailable", exc_info=True)

        # The Store — one hub over everything connectable (supersedes /modules
        # for the Store page; /modules stays for os tiles).
        app.router.add_get("/api/deck/store", handle_deck_store)
        app.router.add_post("/api/deck/store/action", handle_deck_store_action)

        # Ops / Remote Control
        app.router.add_get("/api/deck/ops", handle_deck_ops)
        app.router.add_post("/api/deck/ops/toggle", handle_deck_ops_toggle)
        app.router.add_post("/api/deck/ops/session", handle_deck_ops_session)
        app.router.add_post("/api/deck/ops/quick", handle_deck_ops_quick)

        # LLM Modes routes
        app.router.add_get("/api/deck/llm-modes", handle_deck_llm_modes_get)
        app.router.add_post("/api/deck/llm-modes", handle_deck_llm_modes_update)
        app.router.add_post("/api/deck/llm-modes/detect", handle_deck_llm_modes_detect)

        # Model fallback — what answers when a mode's model fails (Settings → Fallbacks)
        app.router.add_get("/api/deck/llm/fallbacks", handle_deck_llm_fallbacks_get)
        app.router.add_post("/api/deck/llm/fallbacks", handle_deck_llm_fallbacks_post)

        # AI Connections (unified provider connection service)
        app.router.add_get("/api/deck/providers", handle_deck_providers_list)
        # Live model catalog for one connection (model pickers) — exact path,
        # registered before "{connection_id}" can ever shadow it (DELETE only).
        app.router.add_get("/api/deck/providers/models", handle_deck_providers_models)
        app.router.add_post("/api/deck/providers/connect", handle_deck_providers_connect)
        app.router.add_post("/api/deck/providers/oauth/start", handle_deck_providers_oauth_start)
        app.router.add_post("/api/deck/providers/oauth/complete", handle_deck_providers_oauth_complete)
        # NAVIG OS hands its Claude login to the brain, then borrows access tokens
        # (the brain is the only refresher). Both refuse non-local requests.
        app.router.add_post("/api/deck/providers/claude-max/import", handle_deck_providers_claude_import)
        app.router.add_get("/api/deck/providers/claude-max/token", handle_deck_providers_claude_token)
        app.router.add_post("/api/deck/providers/default", handle_deck_providers_default)
        app.router.add_delete("/api/deck/providers/{connection_id}", handle_deck_providers_delete)

        # Desktop browser pane: navig-os advertises its visible pane's CDP endpoint
        # so the agent drives the same browser the user sees (one browser everywhere).
        app.router.add_post("/api/deck/browser/view/register", handle_deck_browser_view_register)
        app.router.add_post("/api/deck/browser/view/clear", handle_deck_browser_view_clear)
        # NAVIG Dock side panel: one streamed browser-agent turn (the extension runs the
        # loop and the page; the daemon thinks through the operator's AI connections).
        app.router.add_post("/api/deck/agent/browser/turn", handle_deck_browser_agent_turn)
        # NAVIG Dock bridge: the paired Dock holds a socket here so agents (MCP dock_*
        # tools, via the bearer-only /dock/call) can drive the operator's own browser.
        app.router.add_post("/api/deck/dock/pair", handle_deck_dock_pair)
        app.router.add_get("/api/deck/dock/bridge", handle_deck_dock_bridge)

        # Admin (Onyx-ported provider registries)
        app.router.add_get("/api/deck/admin/llm-providers", handle_deck_admin_llm_providers)
        app.router.add_get("/api/deck/admin/search-providers", handle_deck_admin_search_providers)
        app.router.add_get("/api/deck/admin/image-providers", handle_deck_admin_image_providers)
        app.router.add_get("/api/deck/admin/voice-providers", handle_deck_admin_voice_providers)
        app.router.add_get("/api/deck/admin/mcp-servers", handle_deck_admin_mcp_servers)
        app.router.add_get("/api/deck/admin/settings", handle_deck_admin_settings)
        app.router.add_get("/api/deck/admin/agents", handle_deck_admin_agents)
        app.router.add_get("/api/deck/admin/connectors", handle_deck_admin_connectors)
        app.router.add_get("/api/deck/admin/document-sets", handle_deck_admin_document_sets)
        app.router.add_get("/api/deck/admin/service-accounts", handle_deck_admin_service_accounts)
        app.router.add_post("/api/deck/admin/settings", handle_deck_admin_settings_update)

        # Social Networks routes
        app.router.add_get("/api/deck/social/status", handle_deck_social_status)
        app.router.add_get("/api/deck/social/telegram", handle_deck_social_telegram_get)
        app.router.add_post("/api/deck/social/telegram", handle_deck_social_telegram_post)
        app.router.add_get("/api/deck/social/telegram/commands", handle_deck_social_telegram_commands)
        app.router.add_get(
            "/api/deck/social/telegram/extensions",
            handle_deck_social_telegram_extensions,
        )
        app.router.add_post(
            "/api/deck/social/telegram/extensions",
            handle_deck_social_telegram_extension_set,
        )
        app.router.add_get("/api/deck/social/adapter/{network}", handle_deck_social_adapter_get)
        app.router.add_post("/api/deck/social/adapter/{network}", handle_deck_social_adapter_post)
        app.router.add_get("/api/deck/social/matrix", handle_deck_social_matrix_get)
        app.router.add_post("/api/deck/social/matrix", handle_deck_social_matrix_update)
        app.router.add_get("/api/deck/social/matrix/bridges", handle_deck_social_matrix_bridges_get)

        # Voice & Audio (per-user TTS config) — replaces in-chat /voice /audio menus
        app.router.add_get("/api/deck/audio", handle_deck_audio_get)
        app.router.add_post("/api/deck/audio", handle_deck_audio_post)
        app.router.add_get("/api/deck/media/providers", handle_deck_media_providers_get)

        # Persona switcher — replaces in-chat /persona /personas.
        # Gated on the free "personas" module (registry toggle → 403 when off).
        from navig.modules.gate import requires_module

        _g_personas = requires_module("personas")
        app.router.add_get("/api/deck/persona", _g_personas(handle_deck_persona_get))
        app.router.add_post("/api/deck/persona", _g_personas(handle_deck_persona_post))

        # Personalization — memory switch, style dials, web search / fast answers /
        # source switches (one document; see routes/personalization.py).
        from navig.gateway.deck.routes.personalization import (
            handle_personalization_context,
            handle_personalization_get,
            handle_personalization_post,
        )

        app.router.add_get("/api/deck/personalization", handle_personalization_get)
        app.router.add_post("/api/deck/personalization", handle_personalization_post)
        # For agents outside core (NAVIG OS chat): style + instructions + recall.
        app.router.add_get(
            "/api/deck/personalization/context", handle_personalization_context
        )

        # NAVIG MIND — shared cognitive/language preferences (one document; see
        # routes/mind.py). The artifact firewall is read-only here.
        from navig.gateway.deck.routes.mind import (
            handle_mind_get,
            handle_mind_post,
        )

        app.router.add_get("/api/deck/mind", handle_mind_get)
        app.router.add_post("/api/deck/mind", handle_mind_post)

        # Web-search control plane — status/config/test for the OS Search-engine
        # section, plus the Pi agent's web_search proxy (routes/search.py).
        from navig.gateway.deck.routes.search import (
            handle_deck_search,
            handle_deck_search_config,
            handle_deck_search_status,
            handle_deck_search_test,
        )

        app.router.add_get("/api/deck/search/status", handle_deck_search_status)
        app.router.add_post("/api/deck/search/config", handle_deck_search_config)
        app.router.add_post("/api/deck/search/test", handle_deck_search_test)
        app.router.add_post("/api/deck/search", handle_deck_search)

        # Chat starter suggestions from the user's own sources (empty chat screen).
        from navig.gateway.deck.routes.starters import handle_starters

        app.router.add_get("/api/deck/suggestions/starters", handle_starters)

        # Creative Mode — Dashboard proposal cards + Settings publishing.
        # (Mode changes stay on the existing /mode + /settings routes: the Agent
        # Mode selector exists exactly once, in Settings → Brain.)
        from navig.gateway.deck.routes.creative import (
            handle_creative_proposal_action,
            handle_creative_proposals,
            handle_creative_publish_get,
            handle_creative_publish_post,
            handle_creative_status,
        )

        app.router.add_get("/api/deck/creative/proposals", handle_creative_proposals)
        app.router.add_get("/api/deck/creative/status", handle_creative_status)
        app.router.add_post(
            "/api/deck/creative/proposals/{id}", handle_creative_proposal_action
        )
        app.router.add_get("/api/deck/creative/publish", handle_creative_publish_get)
        app.router.add_post("/api/deck/creative/publish", handle_creative_publish_post)

        # Ask NAVIG — one-shot conversational reply for the command palette's
        # "Ask NAVIG" row (backs the navig:ask-ai front-end seam).
        app.router.add_post("/api/deck/ask", handle_deck_ask)

        # Vision provider/model — replaces in-chat /provider_vision
        app.router.add_get("/api/deck/vision", handle_deck_vision_get)
        app.router.add_post("/api/deck/vision", handle_deck_vision_post)

        # Memory curation — propose → approve/reject + portable export/import.
        # Mounted under /api/deck for the SPA panel (deck auth) and mirrored at the
        # gateway level (/api/memory + /memory/review page) in routes/core.py.
        from navig.gateway.deck.routes.memory import (
            handle_memory_approve,
            handle_memory_delete,
            handle_memory_export,
            handle_memory_import,
            handle_memory_list,
            handle_memory_pending,
            handle_memory_reject,
            handle_memory_summary,
            handle_memory_update,
        )

        app.router.add_get("/api/deck/memory/facts/pending", handle_memory_pending)
        app.router.add_post("/api/deck/memory/facts/{fact_id}/approve", handle_memory_approve)
        app.router.add_post("/api/deck/memory/facts/{fact_id}/reject", handle_memory_reject)
        app.router.add_get("/api/deck/memory/facts/export", handle_memory_export)
        app.router.add_post("/api/deck/memory/facts/import", handle_memory_import)
        # Saved-memory manager (Personalization page). Deck-auth ONLY: unlike the
        # read-mostly curation routes above, these edit and delete, so they are not
        # mirrored onto the token-less gateway-level /api/memory mount.
        app.router.add_get("/api/deck/memory/facts", handle_memory_list)
        app.router.add_patch("/api/deck/memory/facts/{fact_id}", handle_memory_update)
        app.router.add_delete("/api/deck/memory/facts/{fact_id}", handle_memory_delete)
        app.router.add_get("/api/deck/memory/summary", handle_memory_summary)
        app.router.add_post("/api/deck/memory/summary", handle_memory_summary)

        # Cloud broker/tunnel — exposes CloudManager state to Account → Cloud
        app.router.add_get("/api/deck/cloud/status", handle_deck_cloud_status)

        # Remote NAVIG OS — pairing (QR), paired devices, the kill switch, and the
        # PUBLIC one-time-code redeem the phone reaches through Lighthouse.
        from navig.gateway.deck.routes import os_remote as _os_remote

        _os_remote.register(app)

        # Brain data — the surface a linked machine calls when an MCP tool names a
        # Brain-owned capability (memory key facts, recall). Same auth middleware as any
        # deck route: a brain-link device token is validated there, and the routes
        # themselves refuse a caller that is not linked and refuse to serve when this host
        # is not the data authority.
        from navig.gateway.deck.routes import brain_data as _brain_data

        _brain_data.register(app)

        # Engine control — status, restart, doctor, heal. What NAVIG OS and the
        # Mini App drive the engine with (deck auth, unlike /api/daemon/*).
        from navig.gateway.deck.routes import engine as _engine

        _engine.register(app)

        # License — Phase 3.2. Status + raw token + paste endpoint. The Deck
        # uses these to decide between TRIAL MODE and the full UI.
        app.router.add_get("/api/deck/license/status", handle_deck_license_status)
        app.router.add_get("/api/deck/license/raw", handle_deck_license_raw)
        app.router.add_post("/api/deck/license/paste", handle_deck_license_paste)
        app.router.add_post("/api/deck/cloud/enabled", handle_deck_cloud_enabled)
        # Decision model (Clef) switches — routes/decider.py.
        app.router.add_get("/api/deck/decider", handle_deck_decider_get)
        app.router.add_post("/api/deck/decider", handle_deck_decider_set)
        app.router.add_post("/api/deck/decider/guard", handle_deck_decider_guard)
        app.router.add_post("/api/deck/cloud/restart", handle_deck_cloud_restart)
        app.router.add_post("/api/deck/social/matrix/bridges/deploy", handle_deck_social_matrix_bridges_deploy)

        # Mesh / Flux peer discovery — canonical surface registered by
        # navig.gateway.routes.mesh.register() (registry-backed, computes
        # health from heartbeat last_seen). The /api/deck aliases below exist
        # because the desktop OS brain proxy can ONLY reach /api/deck/*
        # (slice B6) — the SAME NodeRegistry + the SAME live MeshDiscovery
        # (scan = announce() nudge; graceful scanning:false when mesh is
        # off); routing mutation verbs (ping/route/target) stay at the
        # gateway root.
        app.router.add_get("/api/deck/mesh/peers", handle_mesh_peers)
        app.router.add_post("/api/deck/mesh/scan", handle_mesh_scan)

        # Formations + Council — the navig/formations engine over HTTP
        # (slice B6: the archived navig-formations extension's list/agents/
        # Council surfaces, rendered by the OS Mesh app). Council runs call
        # the pre-existing engine entry point (`navig council run`'s
        # run_council); history persists under data_dir()/council/.
        app.router.add_get("/api/deck/formations", handle_formations_list)
        app.router.add_get("/api/deck/formations/active", handle_formation_active)
        app.router.add_get("/api/deck/formations/detail", handle_formation_detail)
        app.router.add_post("/api/deck/formations/council/run", handle_council_run)
        app.router.add_get("/api/deck/formations/council/history", handle_council_history)

        # Runtime (Nodes / Missions / Receipts): served by the CANONICAL
        # /runtime/* contract routes (navig/gateway/routes/runtime.py),
        # registered by register_all_routes() BEFORE this function runs.
        # The deck-shaped duplicates that used to be re-registered here were
        # 100% shadowed (aiohttp resolves the first-registered resource) and
        # have been removed — the deck's lib/api.ts adapts the canonical
        # envelope + contract shapes client-side.

        # LifeOps routes
        app.router.add_get("/api/deck/apps/life", handle_deck_apps_life)
        app.router.add_get("/api/deck/apps/health", handle_deck_apps_health)
        app.router.add_get("/api/deck/apps/tasks", handle_deck_apps_tasks_get)
        app.router.add_post("/api/deck/apps/tasks/add", handle_deck_apps_tasks_add)
        app.router.add_post("/api/deck/apps/tasks/toggle", handle_deck_apps_tasks_toggle)
        app.router.add_post("/api/deck/apps/habits/toggle", handle_deck_apps_habits_toggle)
        app.router.add_get("/api/deck/apps/reminders", handle_deck_apps_reminders_get)
        app.router.add_post("/api/deck/apps/reminders/add", handle_deck_apps_reminders_add)
        app.router.add_delete("/api/deck/apps/reminders/{rid}", handle_deck_apps_reminders_delete)
        app.router.add_get("/api/deck/apps/plans", handle_deck_apps_plans)
        app.router.add_get("/api/deck/apps/finance", handle_deck_apps_finance)
        app.router.add_get("/api/deck/apps/goals", handle_deck_apps_goals)
        app.router.add_post("/api/deck/apps/goals/update-milestone", handle_deck_apps_goals_milestone)
        app.router.add_get("/api/deck/apps/calendar", handle_deck_apps_calendar)

        # Tasks board (pipeline-chain Kanban)
        app.router.add_get("/api/deck/board", handle_board_get)
        app.router.add_post("/api/deck/board/goals", handle_board_goal_create)
        app.router.add_patch("/api/deck/board/goals/{id}", handle_board_goal_update)
        app.router.add_delete("/api/deck/board/goals/{id}", handle_board_goal_delete)
        app.router.add_post("/api/deck/board/goals/{id}/generate", handle_board_goal_generate)
        app.router.add_post("/api/deck/board/goals/{id}/run", handle_board_goal_run)
        app.router.add_get("/api/deck/board/goals/{id}/files", handle_board_goal_files)
        app.router.add_get("/api/deck/board/goals/{id}/files/{path:.+}", handle_board_goal_file)
        app.router.add_get("/api/deck/board/goals/{id}/view/{token}/{path:.+}", handle_board_goal_view)
        app.router.add_post("/api/deck/board/cards", handle_board_card_create)
        app.router.add_patch("/api/deck/board/cards/{id}", handle_board_card_update)
        app.router.add_delete("/api/deck/board/cards/{id}", handle_board_card_delete)
        app.router.add_post("/api/deck/board/cards/{id}/move", handle_board_card_move)
        app.router.add_post("/api/deck/board/cards/{id}/run", handle_board_card_run)
        app.router.add_post("/api/deck/board/cards/{id}/approve", handle_board_card_approve)
        app.router.add_post("/api/deck/board/cards/{id}/reject", handle_board_card_reject)
        app.router.add_post("/api/deck/board/cards/{id}/deps", handle_board_dep_add)
        app.router.add_delete("/api/deck/board/cards/{id}/deps/{dep}", handle_board_dep_remove)
        app.router.add_post("/api/deck/board/cards/{id}/subtasks", handle_board_subtask_add)
        app.router.add_patch("/api/deck/board/subtasks/{id}", handle_board_subtask_update)
        app.router.add_delete("/api/deck/board/subtasks/{id}", handle_board_subtask_delete)
        app.router.add_get("/api/deck/board/briefing", handle_board_briefing)
        app.router.add_get("/api/deck/board/settings", handle_board_settings_get)
        app.router.add_post("/api/deck/board/settings", handle_board_settings_post)

        # Planner — tasks · agenda · reminders · lists · categories (operator-only).
        # Every write goes through navig.pim.service, the one write path.
        app.router.add_get("/api/deck/planner/today", _planner.handle_planner_today)
        app.router.add_get("/api/deck/planner/lists", _planner.handle_planner_lists)
        app.router.add_patch("/api/deck/planner/lists/{id}", _planner.handle_planner_list_update)
        app.router.add_get("/api/deck/planner/categories", _planner.handle_planner_categories)
        app.router.add_post("/api/deck/planner/categories", _planner.handle_planner_category_create)
        app.router.add_post("/api/deck/planner/categories/reorder", _planner.handle_planner_category_reorder)
        app.router.add_patch("/api/deck/planner/categories/{name}", _planner.handle_planner_category_update)
        app.router.add_delete("/api/deck/planner/categories/{name}", _planner.handle_planner_category_delete)
        app.router.add_get("/api/deck/planner/tasks", _planner.handle_planner_tasks)
        app.router.add_post("/api/deck/planner/tasks", _planner.handle_planner_task_create)
        app.router.add_patch("/api/deck/planner/tasks/{id}", _planner.handle_planner_item_update)
        app.router.add_delete("/api/deck/planner/tasks/{id}", _planner.handle_planner_item_delete)
        app.router.add_post("/api/deck/planner/tasks/{id}/done", _planner.handle_planner_task_done)
        app.router.add_post("/api/deck/planner/tasks/{id}/reopen", _planner.handle_planner_task_reopen)
        app.router.add_post("/api/deck/planner/tasks/{id}/move", _planner.handle_planner_task_move)
        app.router.add_get("/api/deck/planner/items/{id}", _planner.handle_planner_item_get)
        app.router.add_get("/api/deck/planner/agenda", _planner.handle_planner_agenda)
        app.router.add_post("/api/deck/planner/agenda", _planner.handle_planner_agenda_create)
        app.router.add_patch("/api/deck/planner/agenda/{id}", _planner.handle_planner_item_update)
        app.router.add_delete("/api/deck/planner/agenda/{id}", _planner.handle_planner_item_delete)
        app.router.add_post("/api/deck/planner/agenda/{id}/accept", _planner.handle_planner_agenda_accept)
        app.router.add_get("/api/deck/planner/reminders", _planner.handle_planner_reminders)
        app.router.add_post("/api/deck/planner/reminders", _planner.handle_planner_reminder_create)
        app.router.add_post("/api/deck/planner/reminders/{source}/{id}/snooze", _planner.handle_planner_reminder_snooze)
        app.router.add_delete("/api/deck/planner/reminders/{source}/{id}", _planner.handle_planner_reminder_cancel)
        app.router.add_get("/api/deck/planner/followups", _planner.handle_planner_followups)
        app.router.add_post("/api/deck/planner/followups/{id}/snooze", _planner.handle_planner_followup_snooze)
        app.router.add_post("/api/deck/planner/followups/{id}/suggest", _planner.handle_planner_followup_suggest)
        app.router.add_get("/api/deck/apps/passport", handle_deck_apps_passport)
        app.router.add_get("/api/deck/apps/wallet", handle_deck_apps_wallet)
        app.router.add_post("/api/deck/apps/wallet/send", handle_deck_apps_wallet_send)
        app.router.add_get("/api/deck/apps/knowledge", handle_deck_apps_knowledge_get)
        app.router.add_post("/api/deck/apps/knowledge/add", handle_deck_apps_knowledge_add)
        # Deploy Ops module gate -- /apps/devops is the Deploy Ops module's
        # public-facing endpoint. Apps/wallet, finance, etc. live in mixed
        # modules and aren't gated at the registration level yet.
        from navig.license import requires_capability as _rc_deploy
        app.router.add_get(
            "/api/deck/apps/devops",
            _rc_deploy("deploy_ops")(handle_deck_apps_devops),
        )
        # Per-app settings (generic — the apps.<id>.settings config subtree).
        # Registered after the static /apps/* data providers above; the fixed
        # /settings tail keeps the dynamic segment collision-free.
        app.router.add_get("/api/deck/apps/{app_id}/settings", handle_deck_app_settings_get)
        app.router.add_post("/api/deck/apps/{app_id}/settings", handle_deck_app_settings_post)

        # Vault routes
        app.router.add_get("/api/deck/vault", handle_deck_vault_list)
        app.router.add_post("/api/deck/vault", handle_deck_vault_add)
        # Website logins — static paths BEFORE /vault/{cred_id} so "logins" is
        # never swallowed by the dynamic credential-id routes.
        app.router.add_get("/api/deck/vault/logins", handle_deck_vault_logins_list)
        app.router.add_get("/api/deck/vault/logins/discover", handle_deck_vault_logins_discover)
        app.router.add_post("/api/deck/vault/logins/capture", handle_deck_vault_login_capture)
        app.router.add_post("/api/deck/vault/logins/remove", handle_deck_vault_login_remove)
        # Local-only (checked in the handler): returns sealed secrets + their passphrase.
        app.router.add_post("/api/deck/vault/export-svg", handle_deck_vault_export_svg)
        app.router.add_get("/api/deck/vault/references", handle_deck_vault_references)
        app.router.add_delete("/api/deck/vault/{cred_id}", handle_deck_vault_delete)
        app.router.add_post("/api/deck/vault/{cred_id}/toggle", handle_deck_vault_toggle)
        app.router.add_post("/api/deck/vault/{cred_id}/test", handle_deck_vault_test)
        app.router.add_post("/api/deck/whisper/install", handle_deck_whisper_install)
        app.router.add_get("/api/deck/whisper/install/status", handle_deck_whisper_install_status)

        # Connectors (OAuth integrations + MCP servers)
        app.router.add_get("/api/deck/connectors", handle_deck_connectors_list)
        # Every service NAVIG knows about, ranked into batches (navig/connectors/catalog).
        app.router.add_get("/api/deck/connectors/catalog", handle_deck_connectors_catalog)
        # OAuth provider redirect target — auth-bypassed (no bearer token on the
        # provider's redirect; PKCE state is the security boundary). MUST be
        # registered before the {connector_id} routes so "oauth" isn't captured.
        app.router.add_get("/api/deck/connectors/oauth/callback", handle_deck_connectors_oauth_callback)
        app.router.add_post("/api/deck/connectors/{connector_id}/connect", handle_deck_connectors_connect)
        app.router.add_post("/api/deck/connectors/{connector_id}/connect/callback", handle_deck_connectors_callback)
        app.router.add_delete("/api/deck/connectors/{connector_id}", handle_deck_connectors_disconnect)
        app.router.add_get("/api/deck/connectors/{connector_id}/health", handle_deck_connectors_health)
        app.router.add_post("/api/deck/connectors/{connector_id}/search", handle_deck_connectors_search)
        app.router.add_post("/api/deck/connectors/{connector_id}/fetch", handle_deck_connectors_fetch)
        app.router.add_post("/api/deck/connectors/{connector_id}/act", handle_deck_connectors_act)
        # One list of every service (connectors + messaging + plugin sources) — routes/services.py
        app.router.add_get("/api/deck/services", handle_deck_services_list)
        app.router.add_post("/api/deck/services/{service_id}/credentials", handle_deck_services_credentials_save)
        app.router.add_delete("/api/deck/services/{service_id}/credentials", handle_deck_services_credentials_delete)
        app.router.add_get("/api/deck/mcp/servers", handle_deck_mcp_list)
        app.router.add_post("/api/deck/mcp/servers", handle_deck_mcp_add)
        app.router.add_delete("/api/deck/mcp/servers/{name}", handle_deck_mcp_remove)

        # Batch — collapse a screen's many GET reads into one round-trip
        app.router.add_post("/api/deck/batch", handle_deck_batch)

        # Hosts / Fleet endpoint
        app.router.add_get("/api/deck/hosts", handle_deck_hosts)

        # Unified Endpoints — a READ-ONLY projection of the home inventory
        # (mutations go through `navig endpoints set` / the NAVIG Reflex).
        app.router.add_get("/api/deck/endpoints", handle_deck_endpoints_list)
        app.router.add_get("/api/deck/endpoints/{endpoint_id}", handle_deck_endpoints_show)

        # Monitor routes — system resources (CPU, RAM, disk, uptime, services, ports)
        app.router.add_get("/api/deck/monitor", handle_deck_monitor_all)
        app.router.add_get("/api/deck/monitor/disk", handle_deck_monitor_disk)
        app.router.add_get("/api/deck/monitor/memory", handle_deck_monitor_memory)
        app.router.add_get("/api/deck/monitor/cpu", handle_deck_monitor_cpu)
        app.router.add_get("/api/deck/monitor/uptime", handle_deck_monitor_uptime)
        app.router.add_get("/api/deck/monitor/services", handle_deck_monitor_services)
        app.router.add_get("/api/deck/monitor/ports", handle_deck_monitor_ports)
        # The dashboard's first poll after a start must not pay for a cold collection.
        # Never under pytest: every test that starts the deck app would scan the REAL
        # machine (services, ports, process names) in the default executor, and the
        # loop's teardown waits for it. On the CI runner's service account that scan
        # outran the 30 s test ceiling and killed workers (main-integration,
        # 2026-12-01). `test_monitor_warm_up_runs_on_startup` registers it directly.
        if "pytest" not in sys.modules:
            try:
                app.on_startup.append(warm_monitor_cache)
            except RuntimeError:  # app already frozen: the first poll warms it instead
                logger.debug("deck: monitor warm-up not registered (app frozen)")

        # Context Engine — memory bank + indexed files + spaces.
        # NOTE: /api/deck/context returns the MEMORY-BANK OVERVIEW (stats / by-source /
        # recent), consumed by the deck Context app. The full PlanContext snapshot
        # (plans + wiki + docs + inbox, == PlanContext.gather()) is a DIFFERENT shape
        # and lives at /api/deck/context/snapshot (handle_deck_plan_context, bound below).
        # Context-snapshot consumers (forge/echo/spaces) must use /context/snapshot.
        app.router.add_get("/api/deck/context", handle_deck_context)
        app.router.add_get("/api/deck/context/files", handle_deck_context_files)
        app.router.add_get("/api/deck/spaces", handle_deck_spaces)

        # Spaces control panel + catalog/marketplace (registry-backed). Static
        # sub-paths (scan/register) registered before the {id} routes so they
        # are never captured by the dynamic segment.
        app.router.add_get("/api/deck/spaces/scan", handle_deck_spaces_scan)
        app.router.add_post("/api/deck/spaces/register", handle_deck_space_register)
        app.router.add_post("/api/deck/spaces/repath", handle_deck_space_repath)
        app.router.add_post("/api/deck/spaces/forget", handle_deck_space_forget)
        app.router.add_post("/api/deck/spaces/{id}/enable", handle_deck_space_enable)
        app.router.add_post("/api/deck/spaces/{id}/disable", handle_deck_space_disable)
        app.router.add_post("/api/deck/spaces/{id}/activate", handle_deck_space_activate)
        app.router.add_post("/api/deck/spaces/{id}/apps", handle_deck_space_apps)
        app.router.add_post("/api/deck/spaces/{id}/app-sections", handle_deck_space_app_sections)
        app.router.add_post("/api/deck/spaces/{id}/books", handle_deck_space_books)
        app.router.add_post("/api/deck/spaces/{id}/info", handle_deck_space_info)
        app.router.add_get("/api/deck/spaces/{id}/relations", handle_deck_space_relations)
        app.router.add_post("/api/deck/spaces/{id}/relations", handle_deck_space_relations_update)
        app.router.add_get("/api/deck/spaces/{id}/context", handle_deck_space_linked_context)
        app.router.add_get("/api/deck/catalog", handle_deck_catalog)
        app.router.add_get("/api/deck/bay", handle_deck_bay)
        app.router.add_post("/api/deck/bay/acquire", handle_deck_bay_acquire)
        app.router.add_post("/api/deck/catalog/install", handle_deck_catalog_install)

        # Plans engine — the project command center (current phase · milestone
        # progress · plan docs) for a space or the active project; powers the
        # OS/deck command-center surfaces (capability formerly locked inside
        # the archived navig-spaces VS Code extension).
        app.router.add_get("/api/deck/plans/state", handle_plans_state)
        app.router.add_get("/api/deck/plans/doc", handle_plans_doc_get)
        app.router.add_post("/api/deck/plans/doc", handle_plans_doc_save)
        app.router.add_post("/api/deck/plans/toggle-task", handle_plans_toggle_task)
        app.router.add_post("/api/deck/plans/phase/advance", handle_plans_phase_advance)
        app.router.add_post("/api/deck/plans/phase/block", handle_plans_phase_block)
        app.router.add_post("/api/deck/plans/phase/unblock", handle_plans_phase_unblock)
        app.router.add_post("/api/deck/plans/phase/complete", handle_plans_phase_complete)
        app.router.add_post("/api/deck/plans/milestone/commit", handle_plans_milestone_commit)
        app.router.add_post("/api/deck/plans/milestone/rollback", handle_plans_milestone_rollback)
        app.router.add_post("/api/deck/plans/generate", handle_plans_generate)

        # Requests — unified "navig asks me for action" stream (approvals +
        # questions + operator proposals). The space picker reuses /spaces.
        app.router.add_get("/api/deck/requests", handle_deck_requests_list)
        app.router.add_post("/api/deck/requests/next-action", handle_deck_requests_next_action)
        app.router.add_post("/api/deck/requests/{request_id}/respond", handle_deck_requests_respond)
        # Plan-step: refine a chosen step into approach variants, then decompose
        # + run it as a tracked board task plan.
        from navig.gateway.deck.routes.plan_steps import (
            handle_plan_step_execute,
            handle_plan_step_refine,
        )
        app.router.add_post("/api/deck/requests/plan-step/refine", handle_plan_step_refine)
        app.router.add_post("/api/deck/requests/plan-step/execute", handle_plan_step_execute)

        # Inbox review queue + sandbox — the plans-scoped `.navig/inbox`
        # lifecycle (pending/review/approved/rejected) with analyse-without-
        # routing; slice B3 of the forge consolidation (archived navig-inbox
        # extension). Static /inbox/review* paths registered BEFORE the
        # dynamic /inbox/{event_id}/* routes below.
        app.router.add_get("/api/deck/inbox/review", handle_inbox_review_list)
        app.router.add_get("/api/deck/inbox/review/item", handle_inbox_review_item)
        app.router.add_post("/api/deck/inbox/review/analyse", handle_inbox_review_analyse)
        app.router.add_post("/api/deck/inbox/review/approve", handle_inbox_review_approve)
        app.router.add_post("/api/deck/inbox/review/reject", handle_inbox_review_reject)
        app.router.add_post("/api/deck/inbox/review/requeue", handle_inbox_review_requeue)

        # Wiki browser + unified memory search — a space's `.navig/wiki`
        # knowledge base (list/read/write/search over the `navig wiki`
        # engine) and the MemoryHub-style budgeted memory query (plans ·
        # git log · wiki index · memory notes); slice B4 of the forge
        # consolidation (archived navig-memory extension). NOTE:
        # /api/deck/memory/query is the UNIFIED SEARCH — the KeyFactStore
        # curation surface stays at /api/deck/memory/facts/* above.
        app.router.add_get("/api/deck/wiki/pages", handle_wiki_pages)
        app.router.add_get("/api/deck/wiki/page", handle_wiki_page_get)
        app.router.add_post("/api/deck/wiki/page", handle_wiki_page_save)
        app.router.add_get("/api/deck/wiki/search", handle_wiki_search)
        app.router.add_get("/api/deck/memory/query", handle_memory_query)

        # Inbox — document routing into navig spaces (live scan + history)
        app.router.add_get("/api/deck/inbox", handle_deck_inbox_list)
        app.router.add_post("/api/deck/inbox/upload", handle_deck_inbox_upload)
        app.router.add_post("/api/deck/inbox/capture", handle_deck_inbox_capture)
        app.router.add_get("/api/deck/inbox/extract-mode", handle_deck_extract_mode_get)
        app.router.add_post("/api/deck/inbox/extract-mode", handle_deck_extract_mode_set)
        app.router.add_get("/api/deck/context/snapshot", handle_deck_plan_context)
        app.router.add_post("/api/deck/inbox/process-all", handle_deck_inbox_process_all)
        app.router.add_post("/api/deck/inbox/{event_id}/route", handle_deck_inbox_route)
        app.router.add_post("/api/deck/inbox/{event_id}/skip", handle_deck_inbox_skip)
        app.router.add_post("/api/deck/inbox/{event_id}/reroute", handle_deck_inbox_reroute)
        app.router.add_post("/api/deck/inbox/{event_id}/promote", handle_deck_inbox_promote)

        # Notifications — cross-channel router: deck feed + per-type×channel matrix
        from navig.gateway.deck.routes.notify import (
            handle_notify_briefing_now,
            handle_notify_explain,
            handle_notify_feed_archive,
            handle_notify_feed_delete,
            handle_notify_feed_groups,
            handle_notify_feed_list,
            handle_notify_feed_media,
            handle_notify_feed_read,
            handle_notify_feed_read_all,
            handle_notify_incident_action,
            handle_notify_incidents,
            handle_notify_monitors_get,
            handle_notify_monitors_post,
            handle_notify_policy,
            handle_notify_prefs_get,
            handle_notify_prefs_post,
            handle_notify_preview,
            handle_notify_pushover,
            handle_notify_signals_get,
            handle_notify_signals_post,
            handle_notify_sms_webhook,
            handle_notify_sources,
            handle_notify_telegram_route,
            handle_notify_test,
        )
        app.router.add_get("/api/deck/notify/feed", handle_notify_feed_list)
        app.router.add_get("/api/deck/notify/feed/groups", handle_notify_feed_groups)
        app.router.add_post("/api/deck/notify/feed/read-all", handle_notify_feed_read_all)
        app.router.add_post("/api/deck/notify/feed/{id}/read", handle_notify_feed_read)
        app.router.add_post("/api/deck/notify/feed/{id}/archive", handle_notify_feed_archive)
        app.router.add_post("/api/deck/notify/feed/{id}/delete", handle_notify_feed_delete)
        app.router.add_get("/api/deck/notify/feed/{id}/media/{n}", handle_notify_feed_media)
        # The weigh-in without Telegram: log a weight from the Feed / NAVIG OS.
        from navig.gateway.deck.routes.weigh import handle_health_weigh_in

        app.router.add_post("/api/deck/health/weigh-in", handle_health_weigh_in)
        # A medication check-in answered from NAVIG OS (same record + double-dose guard).
        from navig.gateway.deck.routes.dose import handle_health_dose

        app.router.add_post("/api/deck/health/dose", handle_health_dose)
        # The evening journal without Telegram: write today's entry from NAVIG OS.
        from navig.gateway.deck.routes.journal_entry import handle_journal_write

        app.router.add_post("/api/deck/journal", handle_journal_write)
        # What the goals ask, and the answer (Mini App); the motivational lines (NAVIG OS).
        from navig.gateway.deck.routes.goal_questions import (
            handle_goal_answer,
            handle_goal_questions,
        )
        from navig.gateway.deck.routes.spark_lines import (
            handle_spark_lines_get,
            handle_spark_lines_save,
        )

        app.router.add_get("/api/deck/goals/questions", handle_goal_questions)
        app.router.add_post("/api/deck/goals/{goal_id}/answer", handle_goal_answer)
        app.router.add_get("/api/deck/habits/lines", handle_spark_lines_get)
        app.router.add_post("/api/deck/habits/lines", handle_spark_lines_save)
        # A TikTok link pasted in NAVIG OS: card / download / transcript into the Feed.
        from navig.gateway.deck.routes.tiktok_feed import handle_tiktok_from_os

        app.router.add_post("/api/deck/media/tiktok", handle_tiktok_from_os)
        app.router.add_get("/api/deck/notify/prefs", handle_notify_prefs_get)
        app.router.add_post("/api/deck/notify/prefs", handle_notify_prefs_post)
        app.router.add_get("/api/deck/notify/sources", handle_notify_sources)
        app.router.add_post("/api/deck/notify/policy", handle_notify_policy)
        app.router.add_get("/api/deck/notify/explain/{feed_id}", handle_notify_explain)
        app.router.add_post("/api/deck/notify/preview", handle_notify_preview)
        app.router.add_get("/api/deck/notify/incidents", handle_notify_incidents)
        app.router.add_post("/api/deck/notify/incidents/{id}", handle_notify_incident_action)
        app.router.add_post("/api/deck/notify/test", handle_notify_test)
        app.router.add_post("/api/deck/notify/telegram-route", handle_notify_telegram_route)
        app.router.add_post("/api/deck/notify/pushover", handle_notify_pushover)
        app.router.add_post("/api/deck/notify/briefing", handle_notify_briefing_now)
        app.router.add_get("/api/deck/notify/sms/webhook", handle_notify_sms_webhook)
        app.router.add_post("/api/deck/notify/sms/webhook", handle_notify_sms_webhook)
        app.router.add_get("/api/deck/notify/signals", handle_notify_signals_get)
        app.router.add_post("/api/deck/notify/signals", handle_notify_signals_post)
        app.router.add_get("/api/deck/notify/monitors", handle_notify_monitors_get)
        app.router.add_post("/api/deck/notify/monitors", handle_notify_monitors_post)

        # Email-ops (filter rules + AI briefings) now lives in the navig-email
        # plugin; it mounts its routes via the gateway:register_routes hook below.

        # Console — navig CLI catalog + streaming exec, and live log tailing
        app.router.add_get("/api/deck/cli/commands", handle_deck_cli_commands)
        app.router.add_post("/api/deck/cli/exec", handle_deck_cli_exec)
        app.router.add_get("/api/deck/logs/sources", handle_deck_logs_sources)
        app.router.add_get("/api/deck/logs", handle_deck_logs_tail)

        # Daily briefing — structured categorized report + regenerate
        app.router.add_get("/api/deck/briefing", handle_deck_briefing)
        app.router.add_post("/api/deck/briefing/regenerate", handle_deck_briefing_regenerate)

        # NetTools — diagnostics
        app.router.add_get("/api/deck/net/server", handle_deck_net_server)
        app.router.add_get("/api/deck/net/dns", handle_deck_net_dns)
        app.router.add_get("/api/deck/net/ssl", handle_deck_net_ssl)
        app.router.add_get("/api/deck/net/whois", handle_deck_net_whois)
        app.router.add_get("/api/deck/net/weather", handle_deck_net_weather)

        # Skills — discovery + detail. The distill POST is registered BEFORE the
        # dynamic /skills/{skill_id} GET; it's a distinct method so there's no
        # shadowing, but keeping it first makes the intent explicit.
        app.router.add_post("/api/deck/skills/distill", handle_deck_skill_distill)
        app.router.add_get("/api/deck/skills", handle_deck_skills)
        app.router.add_get("/api/deck/skills/{skill_id}", handle_deck_skill_detail)

        # Lenses — Tampermonkey-compatible site augmentations, one store for every host
        # (NAVIG OS pane + agent worker, the Chrome extension, navig cdp). Static paths
        # (compiled / preview) are registered BEFORE the dynamic /lenses/{lens_id}.
        app.router.add_get("/api/deck/lenses", handle_deck_lenses)
        app.router.add_post("/api/deck/lenses", handle_deck_lens_save)
        app.router.add_get("/api/deck/lenses/compiled", handle_deck_lenses_compiled)
        app.router.add_post("/api/deck/lenses/preview", handle_deck_lenses_preview)
        app.router.add_get("/api/deck/lenses/reviews", handle_deck_lens_reviews)
        app.router.add_post("/api/deck/lenses/check-updates", handle_deck_lens_check_updates)
        app.router.add_get("/api/deck/lenses/{lens_id}/review", handle_deck_lens_review_get)
        app.router.add_post("/api/deck/lenses/{lens_id}/review", handle_deck_lens_review_post)
        app.router.add_get("/api/deck/lenses/{lens_id}", handle_deck_lens_get)
        app.router.add_patch("/api/deck/lenses/{lens_id}", handle_deck_lens_patch)
        app.router.add_delete("/api/deck/lenses/{lens_id}", handle_deck_lens_delete)

        # Webflows — browser procedures recorded in the Dock, replayed without a model.
        app.router.add_get("/api/deck/webflows", handle_deck_webflows)
        app.router.add_post("/api/deck/webflows", handle_deck_webflow_create)
        app.router.add_get("/api/deck/webflows/{wf_id}/export", handle_deck_webflow_export)
        app.router.add_post("/api/deck/webflows/{wf_id}/secret", handle_deck_webflow_secret)
        app.router.add_get("/api/deck/webflows/{wf_id}", handle_deck_webflow_get)
        app.router.add_put("/api/deck/webflows/{wf_id}", handle_deck_webflow_update)
        app.router.add_delete("/api/deck/webflows/{wf_id}", handle_deck_webflow_delete)

        # Customizations — what the brain actually runs (agents · instructions · hooks ·
        # MCP · tools), for the navig OS Customizations app. Skills keep /skills above.
        app.router.add_get("/api/deck/customize/overview", handle_customize_overview)
        app.router.add_get("/api/deck/customize/agents", handle_customize_agents)
        app.router.add_get("/api/deck/customize/instructions", handle_customize_instructions)
        app.router.add_get(
            "/api/deck/customize/instructions/{name}", handle_customize_instruction_get
        )
        app.router.add_post(
            "/api/deck/customize/instructions/{name}", handle_customize_instruction_save
        )
        app.router.add_get("/api/deck/customize/hooks", handle_customize_hooks)
        app.router.add_get("/api/deck/customize/mcp", handle_customize_mcp)
        app.router.add_patch("/api/deck/customize/mcp/{name}", handle_customize_mcp_patch)
        app.router.add_post(
            "/api/deck/customize/mcp/{name}/connect", handle_customize_mcp_connect
        )
        app.router.add_post(
            "/api/deck/customize/mcp/{name}/disconnect", handle_customize_mcp_disconnect
        )
        app.router.add_get("/api/deck/customize/tools", handle_customize_tools)
        app.router.add_patch("/api/deck/customize/tools/{name}", handle_customize_tool_patch)

        # Operations ledger (read-only) — the recent slice a distill draws from.
        # First surface of the tamper-evident operations history over /api/deck/*.
        app.router.add_get("/api/deck/ledger/recent", handle_deck_ledger_recent)
        # Ledger integrity + confirm-gated Undo — the Activity/audit timeline's
        # chain-status view and its one-click Undo (engines: navig.ledger_chain,
        # navig.undo). verify is read-only; undo previews unless confirm:true.
        app.router.add_get("/api/deck/ledger/verify", handle_deck_ledger_verify)
        app.router.add_post("/api/deck/ledger/undo", handle_deck_ledger_undo)

        # Database — list / tables / query (SSH-backed)
        app.router.add_get("/api/deck/db/hosts", handle_deck_db_hosts)
        app.router.add_post("/api/deck/db/list", handle_deck_db_list)
        app.router.add_post("/api/deck/db/tables", handle_deck_db_tables)
        app.router.add_post("/api/deck/db/query", handle_deck_db_query)

        # Schedule — reminders + crons + triggers + briefing (B5: automations editor)
        app.router.add_get("/api/deck/schedule/reminders", handle_deck_reminders_list)
        app.router.add_post("/api/deck/schedule/reminders", handle_deck_reminders_create)
        app.router.add_delete("/api/deck/schedule/reminders/{reminder_id}", handle_deck_reminder_cancel)
        app.router.add_get("/api/deck/schedule/crons", handle_deck_crons_list)
        app.router.add_post("/api/deck/schedule/crons", handle_deck_crons_create)
        # Literal paths (crons/runs, triggers/history) register BEFORE the
        # dynamic {id} resources so they can never be captured as an id.
        app.router.add_get("/api/deck/schedule/crons/runs", handle_deck_cron_runs)
        app.router.add_post("/api/deck/schedule/crons/{job_id}", handle_deck_cron_update)
        app.router.add_delete("/api/deck/schedule/crons/{job_id}", handle_deck_cron_delete)
        app.router.add_post("/api/deck/schedule/crons/{job_id}/enable", handle_deck_cron_enable)
        app.router.add_post("/api/deck/schedule/crons/{job_id}/disable", handle_deck_cron_disable)
        app.router.add_post("/api/deck/schedule/crons/{job_id}/run", handle_deck_cron_run)
        app.router.add_get("/api/deck/schedule/triggers", handle_deck_triggers_list)
        app.router.add_post("/api/deck/schedule/triggers", handle_deck_triggers_create)
        app.router.add_get("/api/deck/schedule/triggers/history", handle_deck_triggers_history)
        app.router.add_post("/api/deck/schedule/triggers/{trigger_id}", handle_deck_trigger_update)
        app.router.add_delete("/api/deck/schedule/triggers/{trigger_id}", handle_deck_trigger_delete)
        app.router.add_post("/api/deck/schedule/triggers/{trigger_id}/enable", handle_deck_trigger_enable)
        app.router.add_post("/api/deck/schedule/triggers/{trigger_id}/disable", handle_deck_trigger_disable)
        app.router.add_post("/api/deck/schedule/triggers/{trigger_id}/fire", handle_deck_trigger_fire)
        app.router.add_get("/api/deck/schedule/briefing", handle_deck_schedule_briefing)

        # Messages — threads + contacts + send across adapters
        app.router.add_get("/api/deck/messages/threads", handle_deck_messages_threads_list)
        app.router.add_get("/api/deck/messages/threads/{thread_id}", handle_deck_messages_thread_detail)
        app.router.add_get("/api/deck/messages/contacts", handle_deck_messages_contacts)
        app.router.add_post("/api/deck/messages/contacts", handle_deck_messages_contact_add)
        app.router.add_patch("/api/deck/messages/contacts/{alias}", handle_deck_messages_contact_update)
        app.router.add_delete("/api/deck/messages/contacts/{alias}", handle_deck_messages_contact_delete)
        app.router.add_post("/api/deck/messages/send", handle_deck_messages_send)

        # Telegram network manager — rooms, catalog, media analysis, post/edit/delete
        from navig.gateway.deck.routes import telegram_manager as _tg_manager
        _tg_manager.register(app)

        # Telegram Manager (MTProto user-client) — login, dialogs/topics, history
        # backfill, search, organize (forward/move/rename/delete/links/dedupe),
        # Business rights matrix. Wraps the navig.telegram Telethon engine.
        from navig.gateway.deck.routes import telegram_mtproto as _tg_mtproto
        _tg_mtproto.register(app)

        # Discord account manager — servers, channels, roles, members, bans and the
        # moderation log; every write goes through navig.discord.moderation (the same
        # policy + audit path as `navig discord` and the bot's slash commands).
        from navig.gateway.deck.routes import discord as _discord
        _discord.register(app)

        # Telegram bot preferences — what /lang, /voiceon and /help expose, from the
        # Mini App (Settings → Telegram). Same stores the chat commands write.
        from navig.gateway.deck.routes import telegram_bot as _tg_bot
        _tg_bot.register(app)

        # Check-ins (pills, water, the weigh-in's on/off) — Settings → Telegram →
        # Check-ins. Same validation as `navig checkin`.
        from navig.gateway.deck.routes import checkins as _checkins
        _checkins.register(app)

        # Projects hub — every folder with .navig/: docs, todos, context pack.
        # (OS app "Projects"; the money view lives in Finance.)
        from navig.gateway.deck.routes import projects as _projects
        _projects.register(app)

        # Coordination — durable inter-agent/inter-session messages (operator-authored).
        from navig.gateway.deck.routes import coordination as _coordination
        _coordination.register(app)

        # Recall session links — which Claude Code session touched / planned / committed what.
        # Local only; NAVIG Dev's "Sessions for this file" and OS Projects → Sessions read it.
        from navig.gateway.deck.routes import recall as _recall
        _recall.register(app)

        # Prompt library — NAVIG OS → Knowledge → Prompts. Same store as
        # `navig prompts` and the Telegram /prompt command.
        from navig.gateway.deck.routes import prompts as _prompts
        _prompts.register(app)

        # Recall — NAVIG OS → Knowledge → Recall. Read-only views over the same bank as
        # `navig recall` and the MCP recall bundle (navig.recall.query).
        from navig.gateway.deck.routes import recall as _recall
        _recall.register(app)

        # Universal presets (Text/Image/Audio/Video) — Studio's preset picker. Same
        # database as the prompt library; same catalog as `navig presets`.
        from navig.gateway.deck.routes import presets as _presets
        _presets.register(app)

        # Guided setup — one journey (purpose, business profile, template plan, first
        # success) that the OS, Deck, Orb and `navig setup` all read. Operator-only.
        from navig.gateway.deck.routes import onboarding as _onboarding
        _onboarding.register(app)

        # NAVIG Voice — the reader surface the Dock (and any remote client) speaks through.
        from navig.gateway.deck.routes import voice as _voice
        _voice.register(app)
        # Telegram feature switches no other deck route reaches (room catalog, link
        # cards, boot greeting, daily tidy …) — one allowlisted catalog.
        from navig.gateway.deck.routes import telegram_features as _tg_features
        _tg_features.register(app)

        # NAVIG Translate — select a passage in the Dock, translate it, put it back
        # (one route; deck auth answers for it like every other /api/deck/* route).
        from navig.gateway.deck.routes import translate as _translate
        _translate.register(app)

        # Studio — social composer & scheduler — now lives in the navig-social
        # plugin; it mounts its routes via the gateway:register_routes hook below
        # (same seam as navig-harbor). Public core no longer imports it.

        # Remote — SSH-backed host operations
        app.router.add_get("/api/deck/remote/hosts", handle_deck_remote_hosts)
        app.router.add_post("/api/deck/remote/hosts/use", handle_deck_remote_host_use)
        app.router.add_post("/api/deck/remote/hosts/test", handle_deck_remote_host_test)
        app.router.add_get("/api/deck/remote/files", handle_deck_remote_files)
        app.router.add_get("/api/deck/remote/cat", handle_deck_remote_cat)
        app.router.add_post("/api/deck/remote/run", handle_deck_remote_run)
        app.router.add_post("/api/deck/remote/deploy", handle_deck_remote_deploy)
        app.router.add_get("/api/deck/remote/deploy/status", handle_deck_remote_deploy_status)
        app.router.add_post("/api/deck/remote/docker", handle_deck_remote_docker)
        app.router.add_get("/api/deck/remote/backup", handle_deck_remote_backup)
        # Outcome of a deck action that answered 202 pending (approval wait, deferred).
        from navig.gateway.deck.routes._enforce import handle_deck_approval_status

        app.router.add_get("/api/deck/approvals/{request_id}", handle_deck_approval_status)

        # Plugin-provided deck routes: navig-harbor (BizOps/finance, business_ops
        # tier) and navig-social (Studio scheduler, free "social" module). Fire the
        # gateway route hook so any installed plugin mounts its routes here —
        # public core has no hard dependency on them.
        from navig.core.hooks import trigger_hook_sync
        trigger_hook_sync(
            "gateway",
            "register_routes",
            {"app": app, "deck_cfg": deck_cfg, "require_auth": require_auth},
        )

        # Static file serving for Deck SPA
        static_dir = _find_deck_static_dir(deck_cfg.get("static_dir"))
        if static_dir:
            # Next.js compiles its JS/CSS/fonts into /_next/static/* with
            # *absolute* URLs (the build emits <script src="/_next/...">
            # baked into the HTML), so they MUST be served from the root
            # path, not under /deck/. Without this mount the browser gets
            # a wall of 404s for _next/static/chunks/*.js and the Deck
            # UI doesn't render. The static dir's _next/ folder exists
            # because Next's build copies it into out/ during npm run build.
            _next_dir = static_dir / "_next"
            if _next_dir.is_dir():
                app.router.add_static("/_next/", _next_dir, show_index=False)
            # Serve assets (JS, CSS, etc.) — only if the subdirectory actually exists.
            # Mounted at the root path (where index.html references them) and kept
            # at /deck/assets for backward compatibility with older links.
            _assets_dir = static_dir / "assets"
            if _assets_dir.is_dir():
                app.router.add_static("/assets", _assets_dir, show_index=False)
                app.router.add_static("/deck/assets", _assets_dir, show_index=False)
            # Serve other top-level static files (favicon, manifest, icons, …).
            # Registered at root — where the SPA references them — and mirrored
            # under /deck/ for back-compat.
            for f in static_dir.iterdir():
                # Plain filenames only — no path separators, no hidden files, not index.html.
                # Reject symlinks entirely: we serve only real files within the static dir.
                # f comes from iterdir() over a trusted config path, not from user input —
                # no resolve()/relative_to() needed; symlink exclusion prevents traversal.
                if (
                    f.is_file()
                    and not f.is_symlink()
                    and f.name != "index.html"
                    and "/" not in f.name
                    and "\\" not in f.name
                    and not f.name.startswith(".")
                ):

                    async def _serve_static_file(request, fp=f):
                        return web.FileResponse(fp)

                    app.router.add_get(f"/{f.name}", _serve_static_file)
                    app.router.add_get(f"/deck/{f.name}", _serve_static_file)
            # SPA index — served at root (primary) and /deck/* for back-compat.
            app.router.add_get("/deck/{path:.*}", handle_deck_index)
            app.router.add_get("/deck", handle_deck_index)
            app.router.add_get("/deck/", handle_deck_index)

            logger.info("Deck static files registered from %s", static_dir)
        else:
            # Still register the catch-all so it shows a helpful error
            app.router.add_get("/deck/{path:.*}", handle_deck_index)
            app.router.add_get("/deck", handle_deck_index)
            logger.warning("Deck static dir not found — API only, no SPA")

        logger.info("Deck API routes registered at /api/deck/ (auth enabled)")


__all__ = ["register_deck_routes"]
