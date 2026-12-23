"""
Slash-command handler mixin for TelegramChannel - Phase 2 extraction.

Provides every ``_handle_*`` command method plus the CLI dispatch table.
Consumed via multiple-inheritance:

    class TelegramChannel(TelegramVoiceMixin, TelegramCommandsMixin, ...): ...

Every method uses ``self`` to call back into ``TelegramChannel``
(``send_message``, ``_api_call``, ``send_typing``, ``_keep_typing``,
``base_url``, ``_bot_token``, ``_user_model_prefs``, ``_debug_users``,
``allowed_users``, ``on_message``, ``_is_debug_mode``,
``_resolve_model_name``).

Public surface (all slash-command handlers):
  _handle_start, _handle_help, _handle_mode
  _handle_models_command, _probe_bridge_grid, _handle_providers,
  _show_provider_model_picker
  _handle_debug, _handle_trace
  _handle_tier_command, _handle_restart
  _handle_audio_menu, _handle_settings_hub, _handle_providers_and_models
  _handle_briefing, _handle_deck, _handle_skill, _skill_list
  _handle_cli_command, _match_cli_command (_SLASH_CLI_MAP class attr)
  _register_commands, _get_deck_url
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import random
import re
import socket
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from navig.core.aio_subprocess import communicate_or_kill
from navig.core.background import spawn
from navig.core.yaml_io import atomic_write_text
from navig.gateway.channels.types import MessageMetadata
from navig.gateway.channels.utils.decorators import (
    error_handled,
    rate_limited,
    typing_context,
)
from navig.platform.paths import global_config_path, msg_trace_path
from navig.ui.icons import icon as _ni

logger = logging.getLogger(__name__)


def _tr(key: str, **fields: object) -> str:
    """A shared-locale string in the operator's language.

    Never raises: a command that fails to answer is worse than one answered with
    its key, so a broken locale degrades to the key instead of an exception.
    """
    try:
        from navig.core import i18n

        return i18n.t(key, **fields)
    except Exception:  # noqa: BLE001
        return key


# Bindings already pushed to the broker this process lifetime. Avoids
# re-binding the same (user_id, api_key) tuple on every /start (idempotent
# from the broker's perspective, but we don't need the round-trip).
_BROKER_BOUND_TG_IDS: set[int] = set()


async def _maybe_bind_telegram_to_broker(user_id: int) -> None:
    """Tell relay.navig.run to map this Telegram user_id to our daemon.

    Called from ``_handle_start`` when ``cloud.enabled`` is true so the next
    time the user opens the bot's Mini App, ``autoResolveDaemonUrl`` can
    look up the daemon URL by ``telegram_id`` alone.

    Security: this is the ONLY path that calls broker.bind_telegram. The
    user_id comes from Telegram's authenticated long-poll/webhook delivery
    -- the bot token validated the upstream connection, so the user_id is
    trustworthy. We never bind arbitrary or guessed ids.

    Best-effort: failures are logged at debug and never block the /start
    greeting. Already-bound ids are skipped to avoid hammering the broker.
    """
    if not user_id or user_id in _BROKER_BOUND_TG_IDS:
        return
    try:
        from navig.core import Config
        from navig.core.coerce import coerce_bool

        cfg = Config()
        # coerce_bool so a stored "false" string (navig config set) reads as disabled.
        if not coerce_bool(cfg.get("cloud.enabled", True)):  # default ON
            return

        # Lighthouse mode: the daemon dials OUT to its own edge worker (the
        # uplink IS the data path) and is created WITHOUT a broker — it never
        # registers a row on api.navig.run. The lighthouse worker resolves
        # telegram_id -> daemon itself, so a broker bind here would 404 forever.
        # Detect identically to gateway/server.py::_start_cloud_manager
        # (cloud.lighthouse_url OR the NAVIG_LIGHTHOUSE_URL env override).
        import os as _os

        lighthouse_url = (
            cfg.get("cloud.lighthouse_url", "") or _os.environ.get("NAVIG_LIGHTHOUSE_URL", "") or ""
        ).strip()
        cloud_mode = (cfg.get("cloud.mode", "") or "").strip().lower()
        if lighthouse_url and cloud_mode in ("", "lighthouse"):
            logger.debug(
                "broker bind skipped for tg %s: lighthouse mode — the uplink "
                "resolves telegram_id, no api.navig.run row to bind.",
                user_id,
            )
            return

        # Owner allowlist: only bind user_ids that appear in
        # telegram.allowed_users (the de-facto "daemon owner" list set during
        # `navig init`). An empty list means "fresh install, pre-onboarding"
        # -- bind anyone in that case so the first /start still works.
        allowed_raw = cfg.get("telegram.allowed_users") or []
        try:
            allowed: set[int] = {int(x) for x in allowed_raw}
        except (TypeError, ValueError):
            allowed = set()
        if allowed and int(user_id) not in allowed:
            logger.debug(
                "broker bind skipped: tg user %s not in telegram.allowed_users %s",
                user_id,
                sorted(allowed),
            )
            return

        api_key = (cfg.get("deck.api_key") or "").strip()
        if not api_key:
            logger.warning(
                "broker bind skipped for tg %s: deck.api_key is empty — the Mini "
                "App can't resolve this daemon. Run `navig cloud connect`.",
                user_id,
            )
            return
        broker_url = cfg.get("cloud.broker_url", "https://relay.navig.run")

        from navig.cloud.broker_client import BrokerClient, BrokerError

        client = BrokerClient(broker_url, api_key)
        try:
            await client.bind_telegram(int(user_id))
            _BROKER_BOUND_TG_IDS.add(int(user_id))
            logger.info("Telegram user %s bound to this daemon via broker", user_id)
        finally:
            await client.close()
    except BrokerError as exc:
        # 404 from the broker means the daemon hasn't registered its
        # tunnel URL yet (heartbeat hasn't landed). This is a normal
        # boot-time race — CloudManager._bind_telegram_users() runs
        # right after register() succeeds and will bind cleanly within
        # ~1s, so we don't need to warn the operator about a transient
        # condition that fixes itself. Anything else gets the loud log.
        if getattr(exc, "status", None) == 404:
            logger.debug(
                "broker bind_telegram(%s): 404 — daemon not yet registered, "
                "CloudManager retry pending",
                user_id,
            )
        else:
            logger.warning(
                "broker bind_telegram(%s) failed: %r — Mini App will show "
                "'not bound' until this succeeds.",
                user_id,
                exc,
            )
    except Exception as exc:  # noqa: BLE001
        # Visible (not debug): a failed bind is exactly why the Mini App
        # shows "not bound". Catch all non-BrokerError failures here so
        # network / config issues stay loud.
        logger.warning(
            "broker bind_telegram(%s) failed: %r — Mini App will show 'not bound' "
            "until this succeeds.",
            user_id,
            exc,
        )


# Short timeout for non-critical probes and system commands (bridge ping, uptime, df).
_SHORT_CMD_TIMEOUT: float = 2.0
# Generic 5-second timeout for HTTP fetches and subprocess probes.
_PROBE_TIMEOUT: int = 5

# -- Optional keyboard / session / audio-menu deps ----------------------------
try:
    from navig.gateway.channels.telegram_keyboards import (
        _audio_header_text,
        _settings_hub_text,
        build_audio_keyboard,
        build_settings_hub_keyboard,
    )

    _HAS_KEYBOARDS = True
except ImportError:
    _HAS_KEYBOARDS = False

try:
    from navig.gateway.channels.audio_menu import load_config as _load_audio_config
    from navig.gateway.channels.audio_menu import (
        screen_a_keyboard as _audio_screen_a_kb,
    )
    from navig.gateway.channels.audio_menu import screen_a_text as _audio_screen_a_text

    _HAS_AUDIO_MENU = True
except ImportError:
    _HAS_AUDIO_MENU = False

try:
    from navig.gateway.channels.telegram_sessions import get_session_manager

    _HAS_SESSIONS = True
except ImportError:
    _HAS_SESSIONS = False


# Commands that can never be disabled via the Deck UI — disabling them would
# leave users unable to reach the bot's settings UI. Mirror this set in
# navig/gateway/deck/routes/social.py (_TELEGRAM_LOCKED_COMMANDS).
#
# `extensions` (and its `ext` alias) are locked for the same reason, one level
# up: /extensions is the switch for every OTHER switch, so if it could be
# switched off the only route back would be a terminal. It is also claimed by
# the locked `core` Telegram extension, so it cannot be taken away that way
# either — both halves are pinned by
# core/tests/quality/test_telegram_extension_coverage.py.
# Telegram rejects a setMyCommands payload above 100 entries with
# `400 Bad Request: BOT_COMMANDS_TOO_MUCH` — the WHOLE payload, not the excess — so a
# surface that grew to 101 left the bot serving an OLD menu and logged a 400 on every
# boot (outpost, 2026-10-28). Clamp, and name what was left out.
MAX_BOT_COMMANDS: int = 100

LOCKED_COMMANDS: frozenset[str] = frozenset(
    {"start", "help", "settings", "status", "extensions", "ext"}
)


def get_command_style(command: str, default: str = "plain") -> str:
    """Return the user-selected response style for `command`.

    Reads telegram.command_styles map from config. Returns "ai" or "plain".
    Falls back to `default` if no setting or the stored value is unrecognised.
    Never raises.
    """
    try:
        from navig.config import get_config_manager  # type: ignore[import]

        cfg = get_config_manager()
        if cfg is None:
            return default
        tg = cfg.get("telegram") or {}
        if not isinstance(tg, dict):
            return default
        styles = tg.get("command_styles", {}) or {}
        if not isinstance(styles, dict):
            return default
        val = styles.get(command.lstrip("/").strip().lower())
        return val if val in ("ai", "plain") else default
    except Exception:
        return default


def get_disabled_commands() -> set[str]:
    """Return the set of disabled command names (bare, lowercase, no leading slash).

    Reads from config.telegram.disabled_commands. Locked commands are filtered
    out defensively in case the config was hand-edited.
    """
    try:
        from navig.config import get_config_manager  # type: ignore[import]

        cfg = get_config_manager()
        if cfg is None:
            return set()
        tg = cfg.get("telegram") or {}
        if not isinstance(tg, dict):
            return set()
        raw = tg.get("disabled_commands", []) or []
        if not isinstance(raw, list):
            return set()
        out: set[str] = set()
        for item in raw:
            if not isinstance(item, str):
                continue
            name = item.lstrip("/").strip().lower()
            if name and name not in LOCKED_COMMANDS:
                out.add(name)
        return out
    except Exception:
        return set()


def command_is_live(command: str, category: str | None = None) -> bool:
    """True when a command should be OFFERED to the user.

    THE predicate every "should this appear?" surface calls — setMyCommands, the
    ``/help`` text, the Help Encyclopedia and its command detail cards. It folds
    BOTH switches together on purpose:

    * ``telegram.disabled_commands`` — the per-command toggle (Deck → Commands)
    * the Telegram Extensions gate — the per-feature toggle (/extensions)

    Keeping them in one predicate is the point. Before this, ``/help`` filtered
    on NEITHER, so a command switched off in the Deck was still advertised; two
    separate checks at four call sites is how that happens again.

    Locked commands (``/start``, ``/help``, ``/status``, ``/extensions`` …) are
    always live. Never raises — on any error the command stays visible.
    """
    name = command.lstrip("/").strip().lower()
    if name in LOCKED_COMMANDS:
        return True
    try:
        if name in get_disabled_commands():
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        from navig.gateway.channels.telegram_extensions import (  # noqa: PLC0415
            command_enabled,
        )

        return command_enabled(name, category)
    except Exception:  # noqa: BLE001
        return True


def _format_bridge_status(online: bool, url: str) -> str:
    """Return a single HTML line describing Bridge Grid status."""
    _url = html.escape(url)
    if online:
        return f"{_ni('bolt')} " + _tr("tg.cmdx.bridge.online", url=_url)
    return f"{_ni('bolt')} " + _tr("tg.cmdx.bridge.offline", url=_url)


def _escape_markdown_v2(text: str) -> str:
    """Escape text for Telegram MarkdownV2 parse mode."""
    return re.sub(r"([_\*\[\]\(\)~`>#+\-=|{}.!\\])", r"\\\1", str(text))


# -- Slash-command registry ----------------------------------------------------
# Single source of truth for every Telegram slash command.
# Drives: CLI dispatch - bot registration (setMyCommands) - /help text.
# To add a CLI-backed command: one entry here.  Done.


@dataclass
class SlashCommandEntry:
    """Metadata for a single Telegram slash command."""

    command: str  # without leading "/"
    description: str  # shown in Telegram command list and /help
    cli_template: str | None = None  # navig CLI template; ``{args}`` is replaced with user input
    handler: str | None = None  # method name on TelegramCommandsMixin to call directly
    visible: bool = True  # include in /help and setMyCommands
    category: str = "general"  # section heading for /help
    usage: str = ""  # optional usage hint shown in /help (e.g. "/cmd [option]")
    default_args: str = ""  # substituted for {args} when user sends no argument
    no_args_cli: str = ""  # alternative CLI command used when user sends NO argument
    ai_capable: bool = False  # if True, the Deck Commands tab exposes an AI/Plain toggle
    ai_default: str = "plain"  # "ai" or "plain" — fallback when user hasn't picked

    def localized_description(self) -> str:
        """The description in the operator's language (``tg.cmddesc.<command>``).

        The English ``description`` stays authoritative: it is the fallback when a
        locale lacks the entry, so a missing key never leaks onto /help or the menu.
        """
        key = f"tg.cmddesc.{self.command}"
        value = _tr(key)
        return self.description if value == key else value


_SLASH_REGISTRY: list[SlashCommandEntry] = [
    # --- Core ----------------------------------------------------------------
    SlashCommandEntry("start", "Wake up greeting", handler="_handle_start", category="core"),
    SlashCommandEntry(
        "cards",
        "🗂️ Card index — every card family, one press away",
        handler="_handle_cards_index",
        category="core",
        usage="/cards [page]",
    ),
    SlashCommandEntry(
        "poll",
        "🗳️ Native Telegram poll — question | option | option [--multi] [--public] [--quiz=N]",
        handler="_handle_poll",
        category="core",
        usage="/poll Question? | Option A | Option B",
    ),
    SlashCommandEntry(
        "menu",
        "The hub — tasks, agenda, reminders, habits in one card",
        handler="_handle_menu",
        category="core",
        usage="/menu",
    ),
    # Extensions — the switch for every other switch. LOCKED (see LOCKED_COMMANDS)
    # and owned by the locked `core` Telegram extension, so neither the Deck's
    # per-command toggle nor an extension toggle can take it away.
    SlashCommandEntry(
        "extensions",
        "Turn bot features on or off",
        handler="_handle_extensions",
        category="core",
        usage="/extensions",
    ),
    SlashCommandEntry(
        "ext",
        "Turn bot features on or off",
        handler="_handle_extensions",
        category="core",
        visible=False,  # hidden alias — one entry in autocomplete is enough
    ),
    # ── Mesh control (TelegramMeshMixin) ──────────────────────────────────────
    # These four handlers existed, complete and tested, with no registry entry and no
    # dispatcher path — /nodes, /leader, /mesh and /switch were code and nothing else.
    # The handlers live on TelegramMeshMixin, which TelegramChannel does not inherit;
    # the dispatcher resolves them by name against that mixin (see telegram.py).
    SlashCommandEntry(
        "nodes",
        "List mesh peers — role, load, capabilities",
        handler="_handle_mesh_nodes",
        category="mesh",
    ),
    SlashCommandEntry(
        "leader",
        "Show which mesh node is currently leader",
        handler="_handle_mesh_leader",
        category="mesh",
    ),
    SlashCommandEntry(
        "mesh",
        "Mesh mode on/off, or current status",
        handler="_handle_mesh_toggle",
        category="mesh",
        usage="/mesh [on|off|status]",
    ),
    SlashCommandEntry(
        "switch",
        "Hand leadership to another node",
        handler="_handle_mesh_switch",
        category="mesh",
        usage="/switch [host]",
    ),
    SlashCommandEntry(
        "lang",
        "Set the output language (transcripts, briefings) — /lang auto to follow the content",
        handler="_handle_lang",
        category="core",
        usage="/lang [Russian|English|auto]",
    ),
    # The campaign testing centre lives in the navig-distribution plugin. Core only
    # routes the command; a profile without the plugin answers with one line instead of
    # an import traceback.
    SlashCommandEntry(
        "testing",
        "Campaign testing centre — testers, approvals, blockers",
        handler="_handle_testing",
        category="admin",
        usage="/testing",
    ),
    SlashCommandEntry(
        "help",
        "Full command reference",
        handler="_handle_help",
        category="core",
    ),
    SlashCommandEntry(
        "helpme",
        "Command reference (alias)",
        handler="_handle_help",
        category="core",
        visible=False,
    ),
    SlashCommandEntry(
        "status",
        "System and spaces status",
        handler="_handle_status",
        category="core",
        ai_capable=True,
    ),
    SlashCommandEntry(
        "mode",
        "Agent mode: standard, creative",
        handler="_handle_mode",
        category="core",
        usage="/mode [name|list]",
    ),
    # /models /model /routing /router moved to Deck → Account → Model Tier.
    SlashCommandEntry("briefing", "Today's summary", handler="_handle_briefing", category="core"),
    SlashCommandEntry(
        "pin",
        "Pin the last bot message (group chats)",
        handler="_handle_pin_cmd",
        category="utilities",
        usage="/pin",
    ),
    SlashCommandEntry(
        "deck",
        "Open the command deck",
        handler="_handle_deck",
        category="core",
        visible=False,
    ),
    SlashCommandEntry("ping", "Quick alive check", handler="_handle_ping", category="core"),
    SlashCommandEntry(
        "skill",
        "Run a NAVIG skill",
        handler="_handle_skill_cmd",
        category="core",
        usage="/skill list  or  /skill <name>",
    ),
    # --- Monitoring ----------------------------------------------------------
    SlashCommandEntry(
        "disk",
        "💽 Disk usage",
        handler="_handle_disk_cmd",
        category="monitoring",
        ai_capable=True,
    ),
    SlashCommandEntry(
        "memory",
        "🧠 RAM status",
        handler="_handle_memory_cmd",
        category="monitoring",
        ai_capable=True,
    ),
    SlashCommandEntry(
        "cpu",
        "⚡ CPU & load",
        handler="_handle_cpu_cmd",
        category="monitoring",
        ai_capable=True,
    ),
    SlashCommandEntry(
        "uptime",
        "🕐 Server uptime",
        handler="_handle_uptime_cmd",
        category="monitoring",
        ai_capable=True,
    ),
    SlashCommandEntry(
        "services",
        "⚙️ Running services",
        handler="_handle_services_cmd",
        category="monitoring",
    ),
    SlashCommandEntry(
        "ports",
        "🔌 Open ports",
        handler="_handle_ports_cmd",
        category="monitoring",
    ),
    SlashCommandEntry(
        "kill",
        "🛑 Kill processes by group (node/python/chrome-tabs/...)",
        handler="_handle_kill_cmd",
        category="monitoring",
        usage="/kill <group|name> [--force] [--dry-run]",
    ),
    SlashCommandEntry(
        "top",
        "📊 Process list",
        handler="_handle_cpu_cmd",
        visible=False,
        category="monitoring",
    ),
    SlashCommandEntry(
        "df",
        "💽 Disk usage (df)",
        handler="_handle_disk_cmd",
        visible=False,
        category="monitoring",
    ),
    SlashCommandEntry(
        "cron",
        "Crontab",
        cli_template="run \"crontab -l 2>/dev/null || echo 'no crontab'\"",
        visible=False,
        category="monitoring",
    ),
    # --- Docker --------------------------------------------------------------
    SlashCommandEntry(
        "docker",
        "List containers or view logs",
        handler="_handle_docker_cmd",
        category="docker",
        usage="/docker [ps|logs <name>|restart <name>|all]",
    ),
    SlashCommandEntry(
        "logs",
        "Container logs (+ name)",
        cli_template="docker logs {args} -n 50",
        category="docker",
        usage="/logs <container-name>",
    ),
    SlashCommandEntry(
        "restart",
        "Restart container (+ name) or daemon",
        handler="_handle_restart_cmd",
        category="docker",
        usage="/restart [daemon|<container-name>]",
    ),
    SlashCommandEntry(
        "doctor",
        "Health check, with Heal and Restart buttons",
        handler="_handle_doctor_cmd",
        category="core",
    ),
    SlashCommandEntry(
        "os",
        "Is NAVIG OS running? Paired devices",
        handler="_handle_os_cmd",
        category="core",
    ),
    SlashCommandEntry(
        "exec",
        "Execute command in container",
        cli_template="docker exec {args}",
        category="docker",
        usage="/exec <container> <command>",
    ),
    # --- Database ------------------------------------------------------------
    SlashCommandEntry("db", "List databases", cli_template="db list", category="database"),
    SlashCommandEntry(
        "tables",
        "Tables in a database (+ db name)",
        cli_template="db tables {args}",
        category="database",
        usage="/tables <database-name>",
    ),
    SlashCommandEntry(
        "query",
        "Execute SQL query (+ db + query)",
        cli_template='db query "{args}"',
        category="database",
        usage="/query -d <db> <SQL>",
    ),
    # --- Tools ---------------------------------------------------------------
    SlashCommandEntry(
        "hosts",
        "\U0001f5a5\ufe0f Configured servers",
        handler="_handle_hosts_cmd",
        category="tools",
    ),
    SlashCommandEntry(
        "hosttest",
        "Test connectivity to active host",
        handler="_handle_host_test_cmd",
        category="tools",
        usage="/hosttest  — verifies connectivity to active host",
    ),
    SlashCommandEntry(
        "test",
        "Test SSH connectivity to active host",
        handler="_handle_host_test_cmd",
        category="tools",
        usage="/test  — verifies SSH connection",
    ),
    SlashCommandEntry(
        "use",
        "Switch active host (+ name)",
        handler="_handle_use_cmd",
        category="tools",
        usage="/use <hostname>",
    ),
    SlashCommandEntry(
        "apps",
        "List applications on current host",
        handler="_handle_apps_cmd",
        category="tools",
    ),
    SlashCommandEntry(
        "app",
        "Switch active app (+ name)",
        handler="_handle_app_cmd",
        category="tools",
        usage="/app <app-name>",
    ),
    SlashCommandEntry(
        "files",
        "List remote directory contents",
        handler="_handle_files_cmd",
        category="tools",
        usage="/files [path]  — defaults to home dir",
    ),
    SlashCommandEntry(
        "cat",
        "View remote file contents",
        handler="_handle_cat_cmd",
        category="tools",
        usage="/cat <path> [--lines N]",
    ),
    SlashCommandEntry(
        "run",
        "Execute remote command",
        handler="_handle_run_cmd",
        category="tools",
        usage="/run <shell command>",
    ),
    SlashCommandEntry("backup", "Backup status", handler="_handle_backup_cmd", category="tools"),
    SlashCommandEntry(
        "tunnels",
        "List active SSH tunnels",
        cli_template="tunnel list",
        category="tools",
        visible=False,
    ),
    SlashCommandEntry(
        "flows",
        "List available workflows",
        cli_template="flow list",
        category="tools",
        visible=False,
    ),
    SlashCommandEntry(
        "vhosts",
        "List web server virtual hosts",
        cli_template="web vhosts",
        category="tools",
        visible=False,
    ),
    SlashCommandEntry(
        "plans", "Plans and spaces progress", handler="_handle_plans_cmd", category="tools"
    ),
    SlashCommandEntry(
        "plan",
        "Add a plan goal (+ text)",
        handler="_handle_plan_cmd",
        category="tools",
        usage="/plan <goal text>",
    ),
    SlashCommandEntry(
        "space",
        "Switch active space (+ name)",
        handler="_handle_space",
        category="tools",
        usage="/space <name>",
    ),
    SlashCommandEntry(
        "spaces",
        "List available spaces",
        handler="_handle_spaces",
        category="tools",
        usage="/spaces [name]  — name switches directly",
    ),
    SlashCommandEntry(
        "intake",
        "Guided planning questions (Vision/Roadmap/Phase)",
        handler="_handle_intake",
        category="tools",
    ),
    # --- Formatting & Reasoning --------------------------------------------------
    SlashCommandEntry(
        "format",
        "Convert Markdown to Telegram-friendly format",
        handler="_handle_format",
        category="tools",
        usage="/format <text>",
    ),
    SlashCommandEntry(
        "fmt",
        "Format shorthand (alias for /format)",
        handler="_handle_format",
        category="tools",
        visible=False,
    ),
    SlashCommandEntry(
        "think",
        "Reason through a topic — paginated cards",
        handler="_handle_think",
        category="tools",
        usage="/think <topic or question>",
    ),
    SlashCommandEntry(
        "refine",
        "Sharpen your idea with AI clarification",
        handler="_handle_refine_cmd",
        category="tools",
        usage="/refine <idea or text>",
    ),
    # --- Utilities -----------------------------------------------------------
    SlashCommandEntry(
        "ip",
        "Server public IP",
        handler="_handle_ip",
        category="utilities",
        usage="/ip",
        ai_capable=True,
    ),
    SlashCommandEntry("time", "Server time", cli_template='run "date"', category="utilities"),
    SlashCommandEntry(
        "weather",
        "Weather report (optional city)",
        handler="_handle_weather",
        category="utilities",
        usage="/weather [city]",
    ),
    SlashCommandEntry(
        "dns",
        "DNS lookup (+ domain)",
        handler="_handle_dns",
        category="utilities",
        usage="/dns <domain>",
    ),
    SlashCommandEntry(
        "ssl",
        "SSL cert check (+ domain)",
        handler="_handle_ssl",
        category="utilities",
        usage="/ssl <domain>",
    ),
    SlashCommandEntry(
        "whois",
        "Domain whois (+ domain)",
        handler="_handle_whois",
        category="utilities",
        usage="/whois <domain>",
    ),
    SlashCommandEntry(
        "netstat",
        "Network statistics",
        cli_template='run "ss -s"',
        visible=False,
        category="utilities",
    ),
    # --- Model control -------------------------------------------------------
    # /ai /ai_model /mode /big /small /coder /auto moved to:
    #   - Deck → Account → Focus Mode / Model Tier (visual pickers)
    #   - Chat NL phrases (e.g. "use big model", "switch focus to deep work")
    #     handled by nl_settings_intents.py
    # /settings is gone — settings live in the Deck (Account section). Each
    # individual settings command (/voice /audio /mode /ai /providers /persona
    # etc.) has been migrated as documented in the comments above.
    #
    # /providers /provider /provider_voice /provider_hybrid /provider_vision
    # /provider_show /provider_reset moved to Deck → Vault & Admin (LLM
    # provider config uses /api/deck/admin/llm-providers + /api/deck/llm-modes
    # which already exist). The Deck UI for these is part of the existing
    # Vault / Admin section; no in-chat surface is needed.
    # /models_reset moved to Deck → Account → Model Tier ("Auto" choice).
    # --- Voice session toggles ----------------------------------------------
    # Handlers (_handle_voiceon_cmd / _handle_voiceoff_cmd) existed already;
    # these entries wire them into _SLASH_REGISTRY so they appear in /help and
    # are routed by the dynamic slash dispatcher.
    SlashCommandEntry(
        "voiceon",
        "Enable voice replies for this session",
        handler="_handle_voiceon_cmd",
        category="voice",
        usage="/voiceon",
    ),
    SlashCommandEntry(
        "voiceoff",
        "Disable voice replies for this session",
        handler="_handle_voiceoff_cmd",
        category="voice",
        usage="/voiceoff",
    ),
    # --- Diagnostics ---------------------------------------------------------
    # --- User / profile ------------------------------------------------------
    SlashCommandEntry(
        "incognito",
        "Private chat: no memory, nothing saved (/incognito on|off)",
        handler="_handle_incognito_cmd",
        category="diagnostics",
        usage="/incognito [on|off]",
    ),
    SlashCommandEntry(
        "user",
        "Your profile, tier, voice & session info",
        handler="_handle_user",
        category="diagnostics",
    ),
    # --- Diagnostics ---------------------------------------------------------
    SlashCommandEntry(
        "version",
        "Show NAVIG version info",
        handler="_handle_version",
        category="diagnostics",
    ),
    SlashCommandEntry(
        "debug",
        "Package paths, vault, flags",
        handler="_handle_debug",
        category="diagnostics",
    ),
    SlashCommandEntry(
        "trace",
        "Recent conversation history",
        handler="_handle_trace_cmd",
        category="diagnostics",
        usage="/trace  or  /trace debug on|off",
    ),
    SlashCommandEntry(
        "autoheal",
        "Auto-Heal daemon",
        handler="_handle_autoheal",
        category="diagnostics",
        usage="/autoheal [on|off|status|hive on|hive off]",
    ),
    # --- Habits ---------------------------------------------------------------
    # The tracker lives on the phone: the cards arrive here, the taps land here.
    # Leaving `stats` and `pause` CLI-only meant the two things you reach for while
    # holding the phone — "how am I doing?" and "stop for a week" — required a
    # terminal. The second one matters most: without a pause button the reminders
    # get muted in Telegram instead, and a muted reminder is indistinguishable from
    # a broken one.
    SlashCommandEntry(
        "stats",
        "Habit progress — streaks, complete days, which weekday you lose",
        handler="_handle_habit_stats",
        category="habits",
        usage="/stats [7|14|all]",
    ),
    SlashCommandEntry(
        "card",
        "Send today's check-in card now",
        handler="_handle_habit_card",
        category="habits",
    ),
    # --- Todo (the PIM) -------------------------------------------------------
    # `/todo` with no argument opens the card; with one it CAPTURES. One command for
    # both because capture has to be the shortest possible path -- a task you have to
    # navigate to before typing is a task you do not write down.
    SlashCommandEntry(
        "todo",
        "Your task list \u2014 or capture one: /todo Dentist tomorrow 10:30",
        handler="_handle_todo",
        category="todo",
        usage="/todo [task] [when]",
    ),
    # Aliases, hidden from /help and the "/" menu so one feature does not take three
    # slots in a list the operator scrolls. They still route, and they are still owned
    # by the `todo` extension, so switching it off takes all three.
    SlashCommandEntry(
        "t",
        "Capture a task (short for /todo)",
        handler="_handle_todo",
        category="todo",
        visible=False,
    ),
    SlashCommandEntry(
        "task",
        "Capture a task (short for /todo)",
        handler="_handle_todo",
        category="todo",
        visible=False,
    ),
    # --- Prompt library ---------------------------------------------------------
    # `/prompt` with no argument opens favourites/recent; with words it finds and
    # sends the prompt as a rich message (one-tap copy, native "Show More").
    SlashCommandEntry(
        "prompt",
        "Find & send a saved prompt: /prompt debug root cause",
        handler="_handle_prompt",
        category="prompts",
        usage="/prompt [name or words]",
    ),
    SlashCommandEntry(
        "prompts",
        "Browse your prompt library (same as /prompt)",
        handler="_handle_prompt",
        category="prompts",
        visible=False,
    ),
    # --- Read aloud -------------------------------------------------------------
    # Bedtime reader: a text becomes quiet ten-minute audio parts, delivered as they are
    # made. `/read <text>` for short ones; a .txt/.md with the caption `/read` for long
    # ones (a message is capped at 4096 characters — see navig/telegram/read_actions.py).
    SlashCommandEntry(
        "read",
        "Read a text aloud, like a book: /read <text>, or send a .txt with the caption /read",
        handler="_handle_read",
        category="media",
        usage="/read <text> | /read stop | /read go",
    ),
    SlashCommandEntry(
        "book",
        "Read a text aloud (same as /read)",
        handler="_handle_read",
        category="media",
        visible=False,
    ),
    # Appointments live apart from tasks: something to ATTEND, not to DO.
    SlashCommandEntry(
        "agenda",
        "Your appointments, by day",
        handler="_handle_agenda",
        category="todo",
        usage="/agenda",
    ),
    # --- Paper mail (the mailroom) ---------------------------------------------
    # The verb is the caption of a photo/PDF; typed alone it explains the gesture.
    SlashCommandEntry(
        "courrier",
        "Classer une lettre : envoie sa photo ou son PDF avec la l\u00e9gende /courrier",
        handler="_handle_courrier",
        category="paperwork",
        usage="/courrier (l\u00e9gende d'une photo/PDF)",
    ),
    # --- Bot Identity ---
    SlashCommandEntry("about", "Learn about NAVIG", handler="_handle_about", category="core"),
    SlashCommandEntry(
        "auto_start",
        "Auto mode on: reply in groups without @mention, allow auto-continuation",
        handler="_handle_auto_start",
        category="ai",
        usage="/auto_start [persona]",
    ),
    SlashCommandEntry(
        "auto_stop",
        "Auto mode off: groups need an @mention again, no auto-continuation",
        handler="_handle_auto_stop",
        category="ai",
    ),
    SlashCommandEntry(
        "auto_status",
        "Is auto mode on here, and what continuation is doing",
        handler="_handle_auto_status",
        category="ai",
    ),
    SlashCommandEntry(
        "continue",
        "Enable autonomous continuation",
        handler="_handle_continue",
        category="ai",
        usage="/continue [conservative|balanced|aggressive] [space]",
    ),
    SlashCommandEntry(
        "pause",
        "Pause autonomous continuation",
        handler="_handle_pause",
        category="ai",
    ),
    SlashCommandEntry(
        "skip",
        "Skip next auto-continuation turn",
        handler="_handle_skip",
        category="ai",
    ),
    # /persona /personas moved to Deck → Account → AI Persona
    # (+ chat NL: "switch persona to tyler").
    SlashCommandEntry(
        "explain_ai",
        "AI explains any topic",
        handler="_handle_explain_ai",
        category="ai",
        usage="/explain_ai <topic>",
    ),
    SlashCommandEntry(
        "music",
        "Convert music links (beta)",
        handler="_handle_music",
        category="media",
        visible=False,
    ),
    SlashCommandEntry(
        "imagegen",
        "Generate AI images (beta)",
        handler="_handle_imagegen",
        category="media",
        usage="/imagegen <prompt>",
        visible=False,
    ),
    SlashCommandEntry(
        "profile", "View user profiles", handler="_handle_profile", category="social"
    ),
    SlashCommandEntry(
        "quote",
        "Save and view quotes (beta)",
        handler="_handle_quote",
        category="social",
        visible=False,
    ),
    SlashCommandEntry(
        "respect",
        "Show respect to users (beta)",
        handler="_handle_respect",
        category="social",
        visible=False,
    ),
    SlashCommandEntry(
        "currency",
        "Convert currency (beta)",
        handler="_handle_currency",
        category="utilities",
        usage="/currency <query>",
        visible=False,
    ),
    SlashCommandEntry(
        "crypto_list",
        "List cryptocurrencies (beta)",
        handler="_handle_crypto_list",
        category="utilities",
        visible=False,
    ),
    SlashCommandEntry(
        "remindme",
        "Set reminders",
        handler="_handle_remindme",
        category="utilities",
        usage="/remindme <text> in <time>  or  at <time>",
    ),
    SlashCommandEntry(
        "myreminders",
        "List your active reminders",
        handler="_handle_myreminders",
        category="utilities",
        ai_capable=True,
    ),
    SlashCommandEntry(
        "reminders",
        "List your active reminders",
        handler="_handle_myreminders",
        category="utilities",
        visible=False,
    ),
    SlashCommandEntry(
        "cancelreminder",
        "Cancel a reminder",
        handler="_handle_cancelreminder",
        category="utilities",
        usage="/cancelreminder <id>|all",
    ),
    SlashCommandEntry(
        "habits",
        "Habit reminders — pause or resume any of them",
        handler="_handle_habits",
        category="utilities",
    ),
    SlashCommandEntry(
        "health",
        "Weight, sleep and mood — where the week stands",
        handler="_handle_health",
        category="health",
    ),
    SlashCommandEntry(
        "weigh",
        "Log this morning's weight",
        handler="_handle_weigh",
        category="health",
        usage="/weigh [kg]",
    ),
    SlashCommandEntry(
        "body",
        "The weekly check-in card — trend, mood, sleep, treatment",
        handler="_handle_body",
        category="health",
    ),
    SlashCommandEntry(
        "checkins",
        "Today's check-ins — pills, water, weigh-in",
        handler="_handle_checkins",
        category="health",
    ),
    SlashCommandEntry(
        "workout",
        "Quick-add a workout reminder",
        handler="_handle_workout",
        category="utilities",
        usage="/workout [HH:MM]  or  /workout daily HH:MM",
    ),
    SlashCommandEntry(
        "stats_global",
        "Chat activity statistics (beta)",
        handler="_handle_stats_global",
        category="utilities",
        visible=False,
    ),
    SlashCommandEntry(
        "choice",
        "Make random choices",
        handler="_handle_choice",
        category="utilities",
        usage="/choice <a> or <b> [or <c>...]  — also accepts , or |",
    ),
    SlashCommandEntry(
        "kick",
        "Remove user from chat",
        handler="_handle_kick",
        category="admin",
        usage="/kick <@user|id>",
        visible=False,
    ),
    SlashCommandEntry(
        "mute",
        "Silence user temporarily",
        handler="_handle_mute",
        category="admin",
        usage="/mute <@user|id>",
        visible=False,
    ),
    SlashCommandEntry(
        "unmute",
        "Restore user voice",
        handler="_handle_unmute",
        category="admin",
        usage="/unmute <@user|id>",
        visible=False,
    ),
    SlashCommandEntry(
        "search",
        "Find users",
        handler="_handle_search",
        category="admin",
        usage="/search <query>",
        visible=False,
    ),
    # --- Messaging -----------------------------------------------------------
    SlashCommandEntry(
        "send",
        "Send message via any network",
        handler="_handle_messaging_send",
        category="messaging",
        usage="/send @alias [network] message",
    ),
    SlashCommandEntry(
        "sms",
        "Send SMS shortcut",
        handler="_handle_messaging_sms",
        category="messaging",
        usage="/sms @alias message",
    ),
    SlashCommandEntry(
        "wa",
        "Send WhatsApp shortcut",
        handler="_handle_messaging_wa",
        category="messaging",
        usage="/wa @alias message",
    ),
    SlashCommandEntry(
        "thread",
        "List or show threads",
        handler="_handle_messaging_thread",
        category="messaging",
        usage="/thread [id]",
    ),
    SlashCommandEntry(
        "threads",
        "Active conversations",
        handler="_handle_messaging_threads",
        category="messaging",
        usage="/threads [adapter]",
    ),
    SlashCommandEntry(
        "contact",
        "Show or manage a contact",
        handler="_handle_messaging_contact",
        category="messaging",
        usage="/contact @alias",
    ),
    SlashCommandEntry(
        "contacts",
        "List all contacts",
        handler="_handle_messaging_contacts",
        category="messaging",
    ),
    SlashCommandEntry(
        "reply",
        "Reply to active thread",
        handler="_handle_messaging_reply",
        category="messaging",
        usage="/reply [thread_id] message",
    ),
    SlashCommandEntry(
        "messengers",
        "Messaging Adapters Hub",
        handler="_handle_messengers",
        category="messaging",
        usage="/messengers",
    ),
    SlashCommandEntry(
        "messenger",
        "Messaging Adapters Hub (alias)",
        handler="_handle_messengers",
        category="messaging",
        visible=False,
    ),
    # --- Own-account deletions & block evidence ------------------------------
    SlashCommandEntry(
        "deleted",
        "What was recently deleted in your chats",
        handler="_handle_deleted",
        cli_template="telegram deletions deleted --limit {args}",
        category="messaging",
        usage="/deleted [count]",
        default_args="6",
    ),
    SlashCommandEntry(
        "sweep",
        "Check your chats again for deleted messages (+ days)",
        cli_template="telegram deletions scan --days {args} --limit-chats 120",
        category="messaging",
        usage="/sweep [days]",
        default_args="7",
    ),
    SlashCommandEntry(
        "blocked",
        "Who may have blocked you (evidence, never a verdict)",
        cli_template="telegram blocked ledger --limit {args}",
        category="messaging",
        usage="/blocked [count]",
        default_args="6",
    ),
    SlashCommandEntry(
        "blockcheck",
        "Gather fresh block evidence from your recent chats",
        cli_template="telegram blocked scan --limit {args}",
        category="messaging",
        usage="/blockcheck [chats]",
        default_args="50",
    ),
]


def _iter_unique_registry(*, visible_only: bool = False) -> list[SlashCommandEntry]:
    """Return registry entries deduplicated by command, preserving first occurrence."""
    unique: list[SlashCommandEntry] = []
    seen: set[str] = set()
    for entry in _SLASH_REGISTRY:
        key = entry.command.lower()
        if key in seen:
            continue
        seen.add(key)
        if visible_only and not entry.visible:
            continue
        unique.append(entry)
    return unique


def bare_command(text: str) -> str:
    """``"/Status@MyBot now"`` -> ``"status"``. Empty string when *text* is no command.

    Telegram appends ``@botname`` to a command picked from the menu in a group, so
    every exact command match must drop it -- and ``startswith("/skill")`` is not an
    exact match (it is also ``/skills``).
    """
    head = (text or "").strip().split(None, 1)[0] if (text or "").strip() else ""
    if not head.startswith("/"):
        return ""
    return head[1:].split("@", 1)[0].lower()


def command_args(text: str) -> str:
    """Everything after the command token: ``"/auto_start@MyBot tyler"`` -> ``"tyler"``."""
    parts = (text or "").strip().split(None, 1)
    if not parts or not parts[0].startswith("/"):
        return (text or "").strip()
    return parts[1].strip() if len(parts) > 1 else ""


#: Commands that moved to the Mini App, by where they live now (Settings → AI & Models).
#: A bare one used to fall through to the model and get an improvised chat answer.
#: ``/big`` ``/small`` ``/coder`` + text stay one-shot tier prefixes (telegram.py); only
#: the bare word is answered from here. ``settings`` is a LOCKED command with no handler:
#: it is the most-guessed name for "where do I change things", so it must answer.
ONE_SHOT_TIER_PREFIXES: frozenset[str] = frozenset({"big", "small", "coder"})

#: Each value is a pair of locale KEYS (what, where) resolved when the notice is rendered.
MOVED_COMMANDS: dict[str, tuple[str, str]] = {
    "settings": ("tg.cmdx.mv.what.settings", "tg.cmdx.mv.where.settings"),
    "ai": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "model": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "models": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "big": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "small": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "coder": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "auto": ("tg.cmdx.mv.what.tier", "tg.cmdx.mv.where.tier"),
    "routing": ("tg.cmdx.mv.what.routing", "tg.cmdx.mv.where.routing"),
    "router": ("tg.cmdx.mv.what.routing", "tg.cmdx.mv.where.routing"),
    "provider": ("tg.cmdx.mv.what.providers", "tg.cmdx.mv.where.providers"),
    "providers": ("tg.cmdx.mv.what.providers", "tg.cmdx.mv.where.providers"),
    "persona": ("tg.cmdx.mv.what.persona", "tg.cmdx.mv.where.persona"),
    "personas": ("tg.cmdx.mv.what.persona", "tg.cmdx.mv.where.persona"),
    "voice": ("tg.cmdx.mv.what.voice", "tg.cmdx.mv.where.voice"),
    "audio": ("tg.cmdx.mv.what.voice", "tg.cmdx.mv.where.voice"),
}


def moved_command_notice(text: str) -> str | None:
    """The pointer for a moved command, or None when *text* is not one."""
    name = bare_command(text)
    hit = MOVED_COMMANDS.get(name)
    if hit is None or (name in ONE_SHOT_TIER_PREFIXES and command_args(text)):
        return None
    what, where = hit
    if name == "settings":
        return _tr("tg.cmdx.mv.settings_notice")
    return _tr("tg.cmdx.mv.notice", what=_tr(what), where=_tr(where))


# ---------------------------------------------------------------------------
# Help Encyclopedia — interactive category-based navigation
# ---------------------------------------------------------------------------


@dataclass
class _HelpSubcategory:
    """A subcategory inside a help category (for categories with many commands)."""

    key: str
    label: str
    emoji: str
    commands: list[str]  # command names (without /)


@dataclass
class _HelpCategory:
    """Top-level help category shown as a button on the home screen."""

    key: str
    label: str
    emoji: str
    # Either direct commands OR subcategories — never both.
    commands: list[str] | None = None  # command names from _SLASH_REGISTRY
    subcategories: list[_HelpSubcategory] | None = None


#: Every VISIBLE registry command sits in exactly one category here, and every
#: command named here is in the registry -- tests/telegram/test_help_covers_registry.py
#: enforces both, so a new command cannot ship invisible to /help. Hidden beta stubs
#: (/music /quote /imagegen) are deliberately absent: they answer "pending migration".
_HELP_CATEGORIES: list[_HelpCategory] = [
    _HelpCategory(
        key="getting_started",
        label="Getting Started",
        emoji="🚀",
        commands=[
            "start",
            "menu",
            "help",
            "status",
            "doctor",
            "os",
            "ping",
            "about",
            "version",
            "skill",
            "extensions",
            "lang",
            "cards",
        ],
    ),
    _HelpCategory(
        key="focus",
        label="Focus",
        emoji="🎯",
        # Agent modes: standard · creative (retired focus modes normalize to standard).
        commands=["mode", "briefing"],
    ),
    _HelpCategory(
        key="ai_models",
        label="AI Auto Mode",
        emoji="🤖",
        # Model tier, providers, routing, persona and voice live in the Mini App
        # (Settings → AI & Models); the bare commands answer with that pointer.
        subcategories=[
            _HelpSubcategory("auto", "Auto Mode", "🤖", ["auto_start", "auto_stop", "auto_status"]),
            _HelpSubcategory("continuation", "Continuation", "⚡", ["continue", "pause", "skip"]),
        ],
    ),
    _HelpCategory(
        key="monitoring",
        label="Monitoring",
        emoji="📊",
        commands=["disk", "memory", "cpu", "uptime", "services", "ports", "kill"],
    ),
    _HelpCategory(
        key="docker",
        label="Docker",
        emoji="🐳",
        commands=["docker", "logs", "restart", "exec"],
    ),
    _HelpCategory(
        key="database",
        label="Database",
        emoji="🗄",
        commands=["db", "tables", "query"],
    ),
    _HelpCategory(
        key="operations",
        label="Operations",
        emoji="🛠",
        commands=[
            "hosts",
            "test",
            "hosttest",
            "use",
            "apps",
            "app",
            "files",
            "cat",
            "run",
            "backup",
            # The campaign control centre is an operator screen, not a chat command: it
            # belongs next to the other one-word doors an operator opens all day.
            "testing",
        ],
    ),
    _HelpCategory(
        key="planning",
        label="Planning & Spaces",
        emoji="🗂",
        commands=["plans", "plan", "space", "spaces", "intake", "prompt"],
    ),
    _HelpCategory(
        key="todo",
        label="Todo & Reminders",
        emoji="✅",
        commands=["todo", "agenda", "remindme", "myreminders", "cancelreminder"],
    ),
    _HelpCategory(
        key="habits",
        label="Habits & Health",
        emoji="💪",
        commands=["habits", "stats", "card", "workout", "health", "weigh", "body"],
    ),
    _HelpCategory(
        key="messaging",
        label="Messaging",
        emoji="💬",
        commands=[
            "messengers",
            "send",
            "sms",
            "wa",
            "reply",
            "thread",
            "threads",
            "contact",
            "contacts",
            # A poll is a chat message with a question in it, so it lives with Messaging.
            "poll",
            # Deletions and block evidence answer questions about the chats themselves.
            "deleted",
            "sweep",
            "blocked",
            "blockcheck",
        ],
    ),
    _HelpCategory(
        key="mesh",
        label="Mesh",
        emoji="🕸",
        commands=["nodes", "leader", "mesh", "switch"],
    ),
    _HelpCategory(
        key="utilities",
        label="Utilities",
        emoji="🔧",
        subcategories=[
            _HelpSubcategory("network", "Network & DNS", "🌐", ["ip", "dns", "ssl", "whois"]),
            _HelpSubcategory(
                "text", "Text & Reasoning", "📝", ["format", "think", "refine", "explain_ai"]
            ),
            _HelpSubcategory("health", "Habits & Health", "🩺", ["checkins"]),
            _HelpSubcategory(
                "info",
                "Info & Convert",
                "📌",
                ["time", "weather", "currency", "crypto_list", "choice"],
            ),
            _HelpSubcategory("chat", "Chat & Mail", "📎", ["pin", "courrier"]),
        ],
    ),
    _HelpCategory(
        key="voice",
        label="Voice & Audio",
        emoji="🎙",
        # Voice provider/model picking lives in the Mini App (Settings → AI & Models →
        # Voice & audio); these two switch spoken replies for this session. `/read` is the
        # reverse direction: a text becomes audio you listen to (the bedtime reader).
        commands=["voiceon", "voiceoff", "read"],
    ),
    _HelpCategory(
        key="diagnostics",
        label="Diagnostics",
        emoji="🔍",
        commands=["user", "profile", "incognito", "debug", "trace", "autoheal"],
    ),
]

# Quick lookup: command name → SlashCommandEntry
_HELP_CMD_INDEX: dict[str, SlashCommandEntry] = {}


def _ensure_help_cmd_index() -> dict[str, SlashCommandEntry]:
    """Lazily populate the command lookup index."""
    if not _HELP_CMD_INDEX:
        for entry in _iter_unique_registry(visible_only=False):
            _HELP_CMD_INDEX.setdefault(entry.command.lower(), entry)
    return _HELP_CMD_INDEX


def _live_help_commands(names: list[str] | None) -> list[str]:
    """Filter a Help Encyclopedia command list down to what the user can run.

    Resolves each name through the registry so the extension gate sees the real
    ``category``. A name with no registry entry is KEPT — the encyclopedia is
    already known to drift from ``_SLASH_REGISTRY`` (the coverage guard reports
    it), and silently hiding an entry here would disguise that drift as a
    working toggle.
    """
    if not names:
        return []
    idx = _ensure_help_cmd_index()
    out: list[str] = []
    for name in names:
        entry = idx.get(name.lower())
        if entry is None or command_is_live(entry.command, entry.category):
            out.append(name)
    return out


def _help_category_has_live_commands(cat: "_HelpCategory") -> bool:
    """True when a help category still has at least one runnable command."""
    if _live_help_commands(cat.commands):
        return True
    for sub in cat.subcategories or []:
        if _live_help_commands(sub.commands):
            return True
    return False


class ActiveHostUnverifiable(RuntimeError):
    """The operator NAMED an active host that cannot be verified right now.

    ``get_active_host()`` returns ``None`` for that, the same value as "no host is
    configured", so ``... or "localhost"`` turned a transient failure into running the
    command on the gateway machine. Raised instead; ``@error_handled`` replies with it.
    """


class TelegramCommandsMixin:
    _NL_SWITCH_VERBS: tuple[str, ...] = (
        "switch",
        "focus",
        "work on",
        "use",
        "go to",
        "start",
    )
    _NL_INTAKE_VERBS: tuple[str, ...] = (
        "plan",
        "roadmap",
        "improve",
        "strategy",
        "ask me questions",
        "work for",
    )
    _NL_COMMAND_TRIGGERS: tuple[str, ...] = (
        "show",
        "check",
        "list",
        "get",
        "open",
        "run",
        "restart",
        "switch",
        "use",
        "set",
        "enable",
        "disable",
        "start",
        "stop",
        "cancel",
        "convert",
        "explain",
        "generate",
        "remind",
        "mute",
        "unmute",
        "kick",
        "search",
        "status",
        "help",
    )
    _NL_AMBIGUOUS_COMMANDS: set[str] = {
        "use",
        "run",
        "time",
        "plan",
        "mode",
        "auto",
        "big",
        "small",
        "coder",
        "pause",
        "skip",
        "profile",
        "about",  # common English preposition; "tell me about X" must not match /about
    }
    # Commands the generic phrase resolver must never pick. "prompt" is an everyday
    # word ("write me a prompt for…" is a request for the LLM, not for the library),
    # so /prompt is reached from free text only through its own narrow sniff
    # (navig.telegram.prompt_actions.sniff_prompt_request), which also requires a
    # library match before it intercepts anything.
    _NL_SNIFF_ONLY: frozenset[str] = frozenset({"prompt", "prompts"})
    _NL_RISKY_COMMANDS: set[str] = {
        "run",
        "restart",
        "docker",
        "kill",
        "use",
        "space",
        "intake",
        "plan",
        "kick",
        "mute",
        "unmute",
        "search",
    }
    _NL_REQUIRED_ARGS_COMMANDS: set[str] = {
        "logs",
        "tables",
        "use",
        "run",
        "plan",
        "format",
        "think",
        "refine",
        "dns",
        "ssl",
        "whois",
        "currency",
        "choice",
        "kick",
        "mute",
        "unmute",
        "search",
        "persona",
        "explain_ai",
        "imagegen",
        "remindme",
    }
    _NL_DOMAIN_HINTS: dict[str, str] = {
        "money": "finance",
        "budget": "finance",
        "savings": "finance",
        "finance": "finance",
        "health": "health",
        "sleep": "health",
        "fitness": "health",
        "workout": "health",
        "devops": "devops",
        "deploy": "devops",
        "docker": "devops",
        "kubernetes": "devops",
        "infra": "devops",
        "sysops": "sysops",
        "sysadmin": "sysops",
        "uptime": "sysops",
        "patch": "sysops",
        "security": "sysops",
    }

    # (answer key, i18n key of the question). The question text is shown to the operator only —
    # answers are stored under the first element — so it resolves at render time.
    _INTAKE_QUESTIONS: tuple[tuple[str, str], ...] = (
        ("goal", "tg.cmd.intake_q.goal"),
        ("horizon", "tg.cmd.intake_q.horizon"),
        ("constraint", "tg.cmd.intake_q.constraint"),
        ("assumption", "tg.cmd.intake_q.assumption"),
    )

    _NAV_ROOT_SCREEN = "main"

    """Mixin for TelegramChannel - all slash-command handler methods."""

    def _get_navigation_store(self) -> dict[int, dict[str, Any]]:
        store = getattr(self, "_telegram_nav_state", None)
        if not isinstance(store, dict):
            store = {}
            self._telegram_nav_state = store
        return store

    def _get_navigation_state(self, chat_id: int) -> dict[str, Any]:
        store = self._get_navigation_store()
        state = store.get(chat_id)
        if not isinstance(state, dict):
            state = {
                "chat_id": str(chat_id),
                "screen_stack": [self._NAV_ROOT_SCREEN],
                "data": {},
                "message_id": None,
            }
            store[chat_id] = state
        state.setdefault("chat_id", str(chat_id))
        state.setdefault("screen_stack", [self._NAV_ROOT_SCREEN])
        state.setdefault("data", {})
        state.setdefault("message_id", None)
        if not state["screen_stack"]:
            state["screen_stack"] = [self._NAV_ROOT_SCREEN]
        return state

    def _reset_navigation_state(
        self, chat_id: int, message_id: int | None = None
    ) -> dict[str, Any]:
        store = self._get_navigation_store()
        state = {
            "chat_id": str(chat_id),
            "screen_stack": [self._NAV_ROOT_SCREEN],
            "data": {},
            "message_id": message_id,
        }
        store[chat_id] = state
        return state

    async def renderScreen(
        self,
        chat_id: int,
        screen_name: str,
        payload: dict[str, Any] | None = None,
        message_id: int | None = None,
        user_id: int = 0,
        username: str = "",
    ) -> None:
        state = self._get_navigation_state(chat_id)
        state["data"] = payload or {}
        if message_id is not None:
            state["message_id"] = message_id
        target_message_id = state.get("message_id")

        if screen_name == "main":
            # Main menu has been replaced by the conversational context card.
            # Delegate to /start so all nav:home / nav:cancel callbacks land here.
            await self._handle_start(chat_id=chat_id, username="", user_id=user_id)
            return

        if screen_name == "help":
            text, keyboard = self._build_help_home()
            # Append nav footer for renderScreen context
            keyboard.append(
                [
                    {"text": _tr("tg.cmd.btn.back"), "callback_data": "nav:back"},
                    {"text": _tr("status.button.home"), "callback_data": "nav:home"},
                ]
            )
            if target_message_id:
                if (
                    await self.edit_message(
                        chat_id, target_message_id, text, parse_mode="HTML", keyboard=keyboard
                    )
                    is not None
                ):
                    return
            sent = await self.send_message(chat_id, text, parse_mode="HTML", keyboard=keyboard)
            if sent and isinstance(sent, dict):
                state["message_id"] = sent.get("message_id")
            return

        if screen_name == "status":
            await self._handle_status(
                chat_id=chat_id, user_id=user_id, message_id=target_message_id
            )
            return

        if screen_name == "spaces":
            await self._handle_spaces(chat_id=chat_id, message_id=target_message_id)
            return

        if screen_name == "settings":
            await self._handle_settings_hub(
                chat_id=chat_id, user_id=user_id, message_id=target_message_id
            )
            return

        if screen_name == "models":
            await self._handle_models_command(
                chat_id=chat_id, user_id=user_id, message_id=target_message_id
            )
            return

        if screen_name == "providers":
            await self._handle_providers(
                chat_id=chat_id, user_id=user_id, message_id=target_message_id
            )
            return

        if screen_name == "intake":
            await self._handle_intake(
                chat_id=chat_id, user_id=user_id, text="/intake", message_id=target_message_id
            )
            return

        if screen_name == "briefing":
            # `navig.gateway.channels.types` — `navig.gateway.media` has never existed, so
            # the fallback below was taken on every call. Harmless in effect (MessageMetadata
            # is a TypedDict, so `MessageMetadata()` and `dict()` are both `{}`), but it made
            # a dead import look like a supported optional one.
            from navig.gateway.channels.types import MessageMetadata

            await self._handle_briefing(
                chat_id=chat_id,
                user_id=user_id,
                metadata=MessageMetadata(),
                message_id=target_message_id,
            )
            return

        if screen_name == "plans":
            await self._handle_plans_cmd(
                chat_id=chat_id, user_id=user_id, message_id=target_message_id
            )
            return

        if screen_name == "plan":
            await self._handle_plan_cmd(
                chat_id=chat_id, user_id=user_id, message_id=target_message_id
            )
            return
        text = f"{_ni('warn')} {_tr('tg.cmd.screen_failed')}"
        keyboard = [[{"text": _tr("status.button.home"), "callback_data": "nav:home"}]]
        if target_message_id:
            if (
                await self.edit_message(
                    chat_id, target_message_id, text, parse_mode=None, keyboard=keyboard
                )
                is not None
            ):
                return
        sent = await self.send_message(chat_id, text, parse_mode=None, keyboard=keyboard)
        if sent and isinstance(sent, dict):
            state["message_id"] = sent.get("message_id")

    async def navigateTo(
        self,
        chat_id: int,
        screen: str,
        *,
        user_id: int = 0,
        username: str = "",
        payload: dict[str, Any] | None = None,
        message_id: int | None = None,
    ) -> None:
        state = self._get_navigation_state(chat_id)
        stack = list(state.get("screen_stack") or [self._NAV_ROOT_SCREEN])
        if not stack or stack[-1] != screen:
            stack.append(screen)
        state["screen_stack"] = stack
        if message_id is not None:
            state["message_id"] = message_id
        await self.renderScreen(
            chat_id=chat_id,
            screen_name=screen,
            payload=payload,
            message_id=state.get("message_id"),
            user_id=user_id,
            username=username,
        )

    async def navigateBack(
        self,
        chat_id: int,
        *,
        user_id: int = 0,
        username: str = "",
        message_id: int | None = None,
    ) -> None:
        state = self._get_navigation_state(chat_id)
        stack = list(state.get("screen_stack") or [self._NAV_ROOT_SCREEN])
        if len(stack) > 1:
            stack.pop()
        prev = stack[-1] if stack else self._NAV_ROOT_SCREEN
        state["screen_stack"] = stack or [self._NAV_ROOT_SCREEN]
        if message_id is not None:
            state["message_id"] = message_id
        await self.renderScreen(
            chat_id=chat_id,
            screen_name=prev,
            message_id=state.get("message_id"),
            user_id=user_id,
            username=username,
        )

    @staticmethod
    def _build_command_list_for_registration() -> list[dict[str, str]]:
        """Build Telegram command registration payload from visible unique entries.

        Excludes any command whose name appears in telegram.disabled_commands so
        disabled commands vanish from Telegram's autocomplete on next register.
        """
        return [
            {"command": e.command, "description": e.localized_description()}
            for e in _iter_unique_registry(visible_only=True)
            if command_is_live(e.command, e.category)
        ]

    @staticmethod
    def _generate_help_text(deck_enabled: bool = False) -> str:
        """Generate deterministic HTML /help output."""
        import html as _html

        category_titles = {
            "core": _tr("tg.cmdx.help.cat.core"),
            "ai": f"{_ni('brain')} " + _tr("tg.cmdx.help.cat.ai"),
            "spaces": _tr("tg.cmdx.help.cat.spaces"),
            "plans": _tr("tg.cmdx.help.cat.spaces"),
            "tools": _tr("tg.cmdx.help.cat.ops"),
            "ops": _tr("tg.cmdx.help.cat.ops"),
            "system": _tr("tg.cmdx.help.cat.ops"),
        }

        grouped: dict[str, list[SlashCommandEntry]] = {}
        for entry in _iter_unique_registry(visible_only=True):
            if entry.command == "deck" and not deck_enabled:
                continue
            # Never advertise a command the user cannot run. Before this, /help
            # filtered on NOTHING — not even telegram.disabled_commands — so a
            # command switched off in the Deck was still listed here.
            if not command_is_live(entry.command, entry.category):
                continue
            grouped.setdefault(entry.category, []).append(entry)

        lines: list[str] = [
            _tr("tg.cmdx.help.title"),
            "",
            _tr("tg.cmdx.help.intro"),
            "",
        ]

        for category, commands in grouped.items():
            heading = category_titles.get(category, f"📌 {category.replace('_', ' ').title()}")
            lines.append(f"<b>{heading}</b>")
            for entry in commands:
                cmd = f"/{entry.command}"
                desc = _html.escape(
                    (entry.localized_description() or "").strip() or _tr("help.no_description"), quote=False
                )
                lines.append(f"• {cmd} — {desc}")
            lines.append("")

        lines.append(_tr("tg.cmdx.help.footer"))
        return "\n".join(lines).rstrip()

    # -- Core slash handlers ---------------------------------------------------

    @staticmethod
    def _start_system_prompt(tod: str, name_hint: str, ctx_hint: str) -> str:
        """The greeting prompt, assembled. Pure — no LLM call, no I/O.

        It is a function rather than an inline string so a test can assert what is
        actually SENT. The first regression test here checked the language helper
        instead and passed with the directive deleted from the prompt, which is the
        same defect one level up.
        """
        try:
            from navig.core.language import language_directive

            directive = language_directive("greeting", "the same language the user writes in")
        except Exception:  # noqa: BLE001 — a greeting must never fail to send
            directive = "Write the greeting in the same language the user writes in."
        return (
            "You are NAVIG, the user's personal AI operator. "
            "The user just sent /start to open the chat. "
            f"It is {tod}. {name_hint}{ctx_hint} "
            "Reply with ONE warm, conversational greeting — 1 to 2 short sentences. "
            "Use at most a single emoji, only if it feels natural. "
            "Do NOT list commands. Do NOT mention reminders, models, settings, or help. "
            "If context suggests something specific, reference it; otherwise keep it open. "
            # Without this the model answers in ENGLISH, while the away summary sent
            # moments later by this same handler answers in Russian.
            + directive
        )

    async def _handle_start(
        self,
        chat_id: int,
        username: str,
        user_id: int = 0,
        prior_last_active: str | None = None,
    ) -> None:
        """Natural-language greeting only. No status, no command list, no buttons.

        Settings, reminders, model state, and help all live in the Navig Deck.
        Falls back to a fixed line when the LLM is unavailable.
        """
        from navig.core import i18n as _i18n

        fallback_text = _i18n.t("start.fallback")

        # Operator-side narrator trace: show what the daemon is doing when
        # /start hits. Silent on non-TTY (systemd journal stays clean).
        try:
            from navig.core import narrator

            _name_for_trace = (username or "").lstrip("@").strip() or f"user_{user_id}"
            narrator.blank()
            narrator.phase(f"/start from @{_name_for_trace} (user_id={user_id})", icon="brain")
            narrator.step("loading recent session context", icon="gear")
        except Exception:  # noqa: BLE001
            narrator = None  # type: ignore[assignment]

        # Pull a short slice of recent conversation so the greeting can reference
        # what we were working on, rather than always being generic.
        recent_msgs: list[dict[str, str]] = []
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                sess = sm.get_session(chat_id, user_id, is_group=False)
                if sess and sess.messages:
                    for m in sess.messages[-8:]:
                        content = str(getattr(m, "content", "")).strip()
                        if content:
                            recent_msgs.append(
                                {"role": getattr(m, "role", "user"), "content": content}
                            )
            except Exception as _ctx_exc:
                logger.debug("session context skipped for /start: %s", _ctx_exc)

        hour = datetime.now().hour
        if 5 <= hour < 12:
            tod = "morning"
        elif 12 <= hour < 17:
            tod = "afternoon"
        elif 17 <= hour < 22:
            tod = "evening"
        else:
            tod = "late night"

        name = (username or "").lstrip("@").strip()
        name_hint = f"The user's handle is @{name}. " if name else ""
        ctx_hint = (
            "Recent messages are below — if they suggest something natural to resume, hint at it briefly."
            if recent_msgs
            else "There is no prior context."
        )

        system_prompt = self._start_system_prompt(tod, name_hint, ctx_hint)

        greeting: str | None = None
        try:
            from navig.llm.generate import run_llm

            messages = [{"role": "system", "content": system_prompt}]
            messages.extend(recent_msgs)
            messages.append({"role": "user", "content": "/start"})
            if narrator is not None:
                narrator.step(
                    f"calling LLM (mode=summary, context={len(recent_msgs)} msgs)", icon="radio"
                )
            # SYNC run_llm — offload off the gateway event loop so /start doesn't
            # freeze the whole daemon while the greeting LLM call runs.
            import asyncio as _asyncio

            result = await _asyncio.to_thread(run_llm, messages, mode="summary", effort="low")
            text = (getattr(result, "content", "") or "").strip()
            if text:
                greeting = text
        except Exception as _greet_exc:
            logger.debug("LLM greeting failed (non-fatal): %s", _greet_exc)
            if narrator is not None:
                narrator.step(f"LLM greeting failed -> fallback text  ({_greet_exc})", icon="warn")

        # Away summary — a brief context recap when the user returns after a long
        # absence. Gated by memory.away_summary_gap_hours (0 = disabled) and only for
        # DM sessions with prior history. It rides INSIDE the greeting card (folded
        # away), so a return is one message instead of two.
        away_text = ""
        try:
            from navig.config import get_config_manager as _gcm_start
            from navig.gateway.channels.away_summary import build_away_summary
            from navig.gateway.channels.telegram_sessions import (
                get_session_manager as _getsm_start,
            )

            _cfg_start = _gcm_start()
            _gap_hours = float(_cfg_start.get("memory.away_summary_gap_hours", 4) or 4)
            if _gap_hours > 0:
                _sm_start = _getsm_start()
                _sess_start = _sm_start.get_session(chat_id, user_id, is_group=False)
                if _sess_start and _sess_start.messages:
                    _last_active_raw = prior_last_active or _sess_start.last_active
                    _last_active = datetime.fromisoformat(_last_active_raw)
                    _gap_secs = (datetime.now() - _last_active.replace(tzinfo=None)).total_seconds()
                    if _gap_secs >= _gap_hours * 3600:
                        _window = int(
                            _cfg_start.get("memory.away_summary_message_window", 30) or 30
                        )
                        _history = [
                            {"role": m.role, "content": m.content}
                            for m in _sess_start.messages[-_window:]
                        ]
                        _summary = await build_away_summary(_history, config=_cfg_start)
                        if _summary:
                            away_text = _summary
        except Exception as _away_exc:
            logger.debug("away_summary skipped (non-fatal): %s", _away_exc)  # /start must not block

        await self._send_greeting_card(
            chat_id,
            greeting or fallback_text,
            username=username,
            tod=tod,
            away=away_text,
            llm=greeting is not None,
            narrator=narrator,
        )

        # Onboarding handoff block intentionally removed — setup progress now
        # lives in the Navig Deck Welcome flow, not in the chat greeting.

        # ── Cloud broker binding ─────────────────────────────────────────────
        # When cloud.enabled is true, tell the broker on relay.navig.run that
        # this Telegram user maps to our daemon. Idempotent — same user_id +
        # same api_key produces the same binding. The daemon is the source of
        # truth here: it validated the incoming Telegram message via the bot
        # token in its OWN vault, so the user_id is trustworthy.
        try:
            await _maybe_bind_telegram_to_broker(user_id)
        except Exception as _bind_exc:
            logger.debug("cloud broker bind skipped: %s", _bind_exc)

    async def _send_greeting_card(
        self,
        chat_id: int,
        greeting: str,
        *,
        username: str = "",
        tod: str = "morning",
        away: str = "",
        llm: bool = True,
        narrator: Any = None,
    ) -> None:
        """Send the ``/start`` greeting as a card, degrading to plain text.

        The greeting stays words, not a dashboard: one warm paragraph, the return
        recap folded away, one Menu button and a link into the Deck. A core without
        the card kit (or a Telegram that refuses the rich body) still gets the words.
        """
        name = (username or "").lstrip("@").strip()
        deck_url = ""
        try:
            from navig.cloud.rotation import menu_button_url

            deck_url = str(menu_button_url() or "")
        except Exception as _url_exc:  # noqa: BLE001 — a greeting ships without the link
            logger.debug("deck url skipped for /start: %s", _url_exc)

        try:
            from navig.telegram import card_transport, greeting_card

            card = greeting_card.greeting_card(
                greeting, name=name, tod=tod, away=away, deck_url=deck_url
            )
            rows = card.keyboard()
            sent = None
            if card_transport.rich_available(self):
                sent = await self.send_rich_message(
                    chat_id,
                    html=card.rich_html(),
                    fallback_html=card.classic_html(),
                    keyboard=rows,
                )
            if not sent:
                sent = await self.send_message(
                    chat_id, card.classic_html(), parse_mode="HTML", keyboard=rows
                )
        except Exception as _card_exc:  # noqa: BLE001 — /start must always answer
            logger.debug("greeting card failed, sending the words: %s", _card_exc)
            sent = await self.send_message(chat_id, greeting, parse_mode=None)

        if narrator is not None:
            narrator.verdict(
                "Greeting sent  (LLM)" if llm else "Greeting sent  (fallback text)",
                icon="check",
            )
        del sent  # the verdict is the only thing the caller needs

    # -- Help Encyclopedia (interactive, in-place editing) -------------------

    @staticmethod
    def _t(key: str, **fields: object) -> str:
        """A shared-locale string. Never raises — a help screen that fails to
        render is worse than one rendered in the wrong language."""
        try:
            from navig.core import i18n  # noqa: PLC0415

            return i18n.t(key, **fields)
        except Exception:  # noqa: BLE001
            return key

    @staticmethod
    def _help_label(kind: str, key: str, fallback: str) -> str:
        """A category/subcategory name in the operator's language.

        *fallback* is the catalog's English label, which stays authoritative: it
        is what `/help <topic>` matches on, and what renders if a locale entry is
        missing rather than a raw `help.cat.*` key leaking onto the screen.
        """
        value = TelegramCommandsMixin._t(f"help.{kind}.{key}")
        return fallback if value == f"help.{kind}.{key}" else value

    @staticmethod
    def _help_card_data(cb_data: str) -> dict | None:
        """Plain data for one help screen, or ``None`` when the card cannot know it.

        The card layer never reads the catalogue: this gathers the counts, the rows and the
        neighbouring categories, and `navig.telegram.help_card` arranges them. Returning
        ``None`` is the signal to fall back to the text screen that already existed.
        """
        parts = (cb_data or "").split(":")
        if len(parts) < 2 or parts[0] != "help":
            return None

        _t = TelegramCommandsMixin._t
        labels = {
            "keywords_label": _t("help.btn.keywords"),
            "extensions_label": _t("help.btn.extensions"),
            "close_label": _t("help.btn.close"),
            "categories_label": _t("help.btn.categories"),
            "back_label": _t("help.btn.back"),
        }

        if parts[1] == "home":
            idx = _ensure_help_cmd_index()
            live = [
                cat for cat in _HELP_CATEGORIES if _help_category_has_live_commands(cat)
            ]
            categories = []
            for cat in live:
                commands = [
                    c for sub in (cat.subcategories or []) for c in sub.commands
                ] or list(cat.commands or [])
                categories.append(
                    {
                        "key": cat.key,
                        "emoji": cat.emoji,
                        "label": TelegramCommandsMixin._help_label("cat", cat.key, cat.label),
                        "count": len([c for c in commands if c in idx]),
                    }
                )
            return {
                "kind": "home",
                "command_count": len(idx),
                "categories": categories,
                **labels,
            }

        if parts[1] == "c" and len(parts) >= 3:
            cat_key = parts[2]
            cat = next((c for c in _HELP_CATEGORIES if c.key == cat_key), None)
            if cat is None or cat.subcategories:
                # A subcategory chooser is three buttons and no table — leave it text.
                return None
            idx = _ensure_help_cmd_index()
            names = _live_help_commands(cat.commands)
            rows = []
            for name in names:
                entry = idx.get(name)
                if entry is None:
                    continue
                rows.append(
                    {
                        "name": name,
                        "description": entry.localized_description() or "",
                        "callback": f"help:d:{name}:{cat_key}",
                    }
                )
            order = [c.key for c in _HELP_CATEGORIES if _help_category_has_live_commands(c)]
            position = order.index(cat_key) + 1 if cat_key in order else 0
            return {
                "kind": "category",
                "emoji": cat.emoji,
                "label": TelegramCommandsMixin._help_label("cat", cat.key, cat.label),
                "commands": rows,
                "index": position,
                "total": len(order),
                "prev": order[position - 2] if position > 1 else "",
                "next": order[position] if 0 < position < len(order) else "",
                **labels,
            }

        if parts[1] == "d" and len(parts) >= 4:
            name = parts[2]
            back_cat = parts[3]
            idx = _ensure_help_cmd_index()
            entry = idx.get(name)
            if entry is None:
                return None
            cat = next((c for c in _HELP_CATEGORIES if c.key == back_cat), None)
            cat_label = (
                TelegramCommandsMixin._help_label("cat", cat.key, cat.label) if cat else ""
            )
            back = f"help:c:{back_cat}"
            if len(parts) >= 5:
                back = f"help:s:{back_cat}:{parts[4]}"
            return {
                "kind": "command",
                "name": name,
                "description": entry.localized_description() or "",
                "usage": entry.usage or f"/{name}",
                "category_label": cat_label,
                "back_callback": back,
                **labels,
            }

        return None

    @staticmethod
    def _build_help_home() -> tuple[str, list[list[dict[str, str]]]]:
        """Build the Help Encyclopedia home screen (text + keyboard).

        Returns (text, keyboard) for send_message / edit_message.
        """
        _t = TelegramCommandsMixin._t
        lines = [
            _t("help.home.title"),
            "",
            _t("help.home.tap"),
            _t("help.home.natural"),
            _t("help.home.keywords_hint"),
        ]
        text = "\n".join(lines)

        # 2 buttons per row. A category whose every command is switched off is
        # omitted — a button leading to an empty screen is worse than no button.
        rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for cat in _HELP_CATEGORIES:
            if not _help_category_has_live_commands(cat):
                continue
            row.append(
                {
                    "text": f"{cat.emoji} "
                    + TelegramCommandsMixin._help_label("cat", cat.key, cat.label),
                    "callback_data": f"help:c:{cat.key}",
                }
            )
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        # Reply-keyword actions (translate / summarize / music / … — not slash commands)
        rows.append([{"text": _t("help.btn.keywords"), "callback_data": "help:t"}])
        # The switch for every other switch — how a user learns their /help list
        # is shorter than someone else's.
        rows.append([{"text": _t("help.btn.extensions"), "callback_data": "xt:r"}])
        # Close button
        rows.append([{"text": _t("help.btn.close"), "callback_data": "help:close"}])
        return text, rows

    @staticmethod
    def _build_help_transforms() -> tuple[str, list[list[dict[str, str]]]]:
        """The reply-keyword actions screen (/help transforms) — sourced from reply_actions."""
        from navig.telegram import reply_actions

        return reply_actions.help_text(), [
            [{"text": TelegramCommandsMixin._t("help.btn.back"), "callback_data": "help:home"}]
        ]

    @staticmethod
    def _build_help_category(cat_key: str) -> tuple[str, list[list[dict[str, str]]]] | None:
        """Build a category detail or subcategory-chooser screen.

        Returns ``None`` when *cat_key* is not found.
        """
        cat = next((c for c in _HELP_CATEGORIES if c.key == cat_key), None)
        if cat is None:
            return None
        # Every command in it is switched off — treat as absent, so a stale
        # button from an older card lands on "not found" rather than an empty
        # screen that looks broken.
        if not _help_category_has_live_commands(cat):
            return None

        idx = _ensure_help_cmd_index()
        cat_label = TelegramCommandsMixin._help_label("cat", cat.key, cat.label)

        # -- Category with subcategories → show sub-buttons ----------------
        if cat.subcategories:
            lines = [
                f"{cat.emoji}  <b>{cat_label}</b>",
                "",
                TelegramCommandsMixin._t("help.choose_section"),
            ]
            rows: list[list[dict[str, str]]] = []
            for sub in cat.subcategories:
                if not _live_help_commands(sub.commands):
                    continue
                rows.append(
                    [
                        {
                            "text": f"{sub.emoji} "
                            + TelegramCommandsMixin._help_label("sub", sub.key, sub.label),
                            "callback_data": f"help:s:{cat_key}:{sub.key}",
                        }
                    ]
                )
            rows.append(
                [
                    {
                        "text": TelegramCommandsMixin._t("help.btn.categories"),
                        "callback_data": "help:home",
                    },
                    {
                        "text": TelegramCommandsMixin._t("help.btn.close"),
                        "callback_data": "help:close",
                    },
                ]
            )
            return "\n".join(lines), rows

        # -- Category with direct commands ---------------------------------
        cmds = _live_help_commands(cat.commands)
        lines = [
            f"{cat.emoji}  <b>{cat_label}</b>",
            "",
        ]
        for cmd_name in cmds:
            entry = idx.get(cmd_name)
            if entry:
                desc = entry.localized_description() or TelegramCommandsMixin._t("help.no_description")
                lines.append(f"• /{cmd_name} — {desc}")
            else:
                lines.append(f"• /{cmd_name}")
        text = "\n".join(lines)

        rows = []
        # Command detail buttons — 2 per row
        row: list[dict[str, str]] = []
        for cmd_name in cmds:
            if idx.get(cmd_name):
                row.append(
                    {
                        "text": f"/{cmd_name}",
                        "callback_data": f"help:d:{cmd_name}:{cat_key}",
                    }
                )
                if len(row) == 2:
                    rows.append(row)
                    row = []
        if row:
            rows.append(row)
        rows.append(
            [
                {
                    "text": TelegramCommandsMixin._t("help.btn.categories"),
                    "callback_data": "help:home",
                },
                {
                    "text": TelegramCommandsMixin._t("help.btn.close"),
                    "callback_data": "help:close",
                },
            ]
        )
        return text, rows

    @staticmethod
    def _build_help_subcategory(
        cat_key: str, sub_key: str
    ) -> tuple[str, list[list[dict[str, str]]]] | None:
        """Build a subcategory command-list screen."""
        cat = next((c for c in _HELP_CATEGORIES if c.key == cat_key), None)
        if cat is None or not cat.subcategories:
            return None
        sub = next((s for s in cat.subcategories if s.key == sub_key), None)
        if sub is None:
            return None
        live = _live_help_commands(sub.commands)
        if not live:
            return None

        idx = _ensure_help_cmd_index()
        # HTML: no escape needed — use element tags instead

        sub_label = TelegramCommandsMixin._help_label("sub", sub.key, sub.label)
        cat_label = TelegramCommandsMixin._help_label("cat", cat.key, cat.label)
        lines = [
            f"{sub.emoji}  <b>{sub_label}</b>",
            f"<i>{cat.emoji} {cat_label}</i>",
            "",
        ]
        for cmd_name in live:
            entry = idx.get(cmd_name)
            if entry:
                import html as _html

                desc = _html.escape(
                    entry.localized_description() or TelegramCommandsMixin._t("help.no_description"),
                    quote=False,
                )
                lines.append(f"• /{cmd_name} — {desc}")
            else:
                lines.append(f"• /{cmd_name}")
        text = "\n".join(lines)

        rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for cmd_name in live:
            if idx.get(cmd_name):
                row.append(
                    {
                        "text": f"/{cmd_name}",
                        "callback_data": f"help:d:{cmd_name}:{cat_key}:{sub_key}",
                    }
                )
                if len(row) == 2:
                    rows.append(row)
                    row = []
        if row:
            rows.append(row)
        rows.append(
            [
                {
                    "text": f"◀ {cat.emoji} {cat_label}",
                    "callback_data": f"help:c:{cat_key}",
                },
                {
                    "text": TelegramCommandsMixin._t("help.btn.close"),
                    "callback_data": "help:close",
                },
            ]
        )
        return text, rows

    @staticmethod
    def _build_help_command_detail(
        cmd_name: str,
        back_cat: str,
        back_sub: str | None = None,
    ) -> tuple[str, list[list[dict[str, str]]]] | None:
        """Build a single-command detail screen."""
        idx = _ensure_help_cmd_index()
        entry = idx.get(cmd_name)
        if entry is None:
            return None
        # A stale detail button for a command whose extension is now off lands on
        # "not found" rather than a page describing something that will not run.
        if not command_is_live(entry.command, entry.category):
            return None

        import html as _html

        desc = _html.escape(
            entry.localized_description() or TelegramCommandsMixin._t("help.no_description"), quote=False
        )
        lines = [
            f"<b>/{entry.command}</b>",
            "",
            f"📄 {desc}",
        ]
        if entry.usage:
            lines.append(
                f"\n💡 <b>{TelegramCommandsMixin._t('help.detail.usage')}</b>"
                f"  <code>{entry.usage}</code>"
            )
        if entry.cli_template:
            lines.append(
                f"🔗 <b>{TelegramCommandsMixin._t('help.detail.cli')}</b>"
                f"  <code>{entry.cli_template}</code>"
            )
        lines.append(
            f"\n📁 <b>{TelegramCommandsMixin._t('help.detail.category')}</b>  {entry.category}"
        )

        text = "\n".join(lines)

        # Back button
        if back_sub:
            back_data = f"help:s:{back_cat}:{back_sub}"
        else:
            back_data = f"help:c:{back_cat}"
        keyboard = [
            [
                {"text": TelegramCommandsMixin._t("help.btn.back"), "callback_data": back_data},
                {
                    "text": TelegramCommandsMixin._t("help.btn.home"),
                    "callback_data": "help:home",
                },
                {
                    "text": TelegramCommandsMixin._t("help.btn.close"),
                    "callback_data": "help:close",
                },
            ],
        ]
        return text, keyboard

    async def _handle_help_callback(self, cb_data: str, chat_id: int, message_id: int) -> None:
        """Route a ``help:*`` callback to the correct builder and edit in-place."""
        parts = cb_data.split(":")

        # help:close → delete the message
        if len(parts) >= 2 and parts[1] == "close":
            try:
                await self._api_call(
                    "deleteMessage",
                    {"chat_id": chat_id, "message_id": message_id},
                )
            except Exception:
                logger.debug("help: deleteMessage failed for %s/%s", chat_id, message_id)
            return

        result: tuple[str, list] | None = None

        if len(parts) >= 2 and parts[1] == "home":
            result = TelegramCommandsMixin._build_help_home()

        elif len(parts) >= 2 and parts[1] == "t":
            result = TelegramCommandsMixin._build_help_transforms()

        elif len(parts) >= 3 and parts[1] == "c":
            result = TelegramCommandsMixin._build_help_category(parts[2])

        elif len(parts) >= 4 and parts[1] == "s":
            result = TelegramCommandsMixin._build_help_subcategory(parts[2], parts[3])

        elif len(parts) >= 4 and parts[1] == "d":
            cmd_name = parts[2]
            back_cat = parts[3]
            back_sub = parts[4] if len(parts) >= 5 else None
            result = TelegramCommandsMixin._build_help_command_detail(cmd_name, back_cat, back_sub)

        # A card when the screen has data worth arranging (home, a category, a command);
        # the text screens stay for the shapes a table cannot improve.
        try:
            from navig.telegram import card_transport, help_card  # noqa: PLC0415

            card = help_card.card_from(TelegramCommandsMixin._help_card_data(cb_data))
            if card is not None and await card_transport.edit_card(
                self, chat_id, message_id, card
            ):
                return
        except Exception as exc:  # noqa: BLE001 — a card must never break /help
            logger.debug("help card edit failed, falling back to text: %s", exc)

        if result is None:
            # Fallback — return to home
            result = TelegramCommandsMixin._build_help_home()

        text, keyboard = result
        await self.edit_message(chat_id, message_id, text, parse_mode="HTML", keyboard=keyboard)

    async def _handle_help(
        self,
        chat_id: int,
        message_id: int | None = None,
        topic: str | None = None,
    ) -> None:
        """Interactive help encyclopedia (/help [topic], /helpme).

        When *topic* matches a ``_HELP_CATEGORIES`` key (e.g. ``/help docker``),
        opens that category screen directly instead of the home screen.
        Subsequent navigation happens via ``help:*`` callbacks that edit the
        message in-place.
        """
        result = None
        if topic:
            if topic.lower() in ("transforms", "keywords", "reply", "keys"):
                result = TelegramCommandsMixin._build_help_transforms()
            else:
                result = TelegramCommandsMixin._build_help_category(topic.lower())
                if result is None:
                    # Unknown topic — try matching by label (case-insensitive)
                    # Both names resolve: the English catalog label keeps working in
                    # every language, and the localized one starts working too —
                    # otherwise localizing the button would break `/help <that button>`
                    # for exactly the operator who can now read it.
                    wanted = topic.lower()
                    result = next(
                        (
                            TelegramCommandsMixin._build_help_category(cat.key)
                            for cat in _HELP_CATEGORIES
                            if wanted
                            in {
                                cat.label.lower(),
                                TelegramCommandsMixin._help_label(
                                    "cat", cat.key, cat.label
                                ).lower(),
                            }
                        ),
                        None,
                    )
        text, keyboard = result if result is not None else TelegramCommandsMixin._build_help_home()
        sent = await self.send_message(chat_id, text, parse_mode="HTML", keyboard=keyboard)
        # Track the message so future nav: callbacks can edit it
        if sent and isinstance(sent, dict):
            state = self._get_navigation_state(chat_id)
            state["message_id"] = sent.get("message_id")

    async def _handle_ping(self, chat_id: int, **_: Any) -> None:
        """Minimal alive heartbeat (/ping). Use /status for full diagnostics."""
        await self.send_message(chat_id, _tr("tg.cmd.pong"), parse_mode="HTML")

    # ── Habits: the tracker, reachable from the phone it already lives on ──────

    async def _handle_agenda(self, chat_id: int, **_: Any) -> None:
        """`/agenda` — upcoming appointments by day, plus proposals to confirm."""
        from navig.telegram import agenda_actions

        await agenda_actions.send(self, chat_id)

    async def _handle_prompt(self, chat_id: int, text: str = "", **_: Any) -> None:
        """`/prompt [name or words]` — send a saved prompt, or a picker of matches."""
        from navig.telegram import prompt_actions

        argument = (text or "").split(" ", 1)[1].strip() if " " in (text or "") else ""
        await prompt_actions.handle_command(self, chat_id, argument)

    async def _handle_read(self, chat_id: int, text: str = "", **_: Any) -> None:
        """`/read [stop | go | status | <text>]` — be read to, like a book."""
        from navig.telegram import read_actions

        argument = (
            (text or "").split(None, 1)[1].strip() if len((text or "").split(None, 1)) > 1 else ""
        )
        await read_actions.handle_command(self, chat_id, argument)

    async def _handle_todo(
        self, chat_id: int, text: str = "", user_id: int | None = None, **_: Any
    ) -> None:
        """`/todo` \u2014 open the list, or capture a task when given one.

        One command for both because capture must be the shortest possible path: a
        task you have to navigate to before you can type is a task you do not write
        down. `/todo Dentist tomorrow 10:30` is one message from lock screen to list.

        Owner only: the list is the operator's personal one, and an allowed group
        admits every member.
        """
        from navig.telegram import todo_actions

        refusal = todo_actions.owner_refusal(user_id)
        if refusal:
            await self._api_call("sendMessage", {"chat_id": chat_id, "text": refusal})
            return

        argument = (text or "").split(" ", 1)[1].strip() if " " in (text or "") else ""

        if argument:
            created = todo_actions.capture(argument)
            if created is None:
                await self._api_call(
                    "sendMessage",
                    {"chat_id": chat_id, "text": _tr("tg.cmd.todo_empty")},
                )
                return

        # A capture answers with what was saved and one tap to file it; a bare /todo
        # opens the list. The list is a card: a chat that renders rich messages gets
        # real headings and a bulleted list, every other chat the classic projection
        # of the same structure, with the same buttons either way.
        if argument and created is not None:
            body, keyboard = todo_actions.build_added(created)
            sent = await self._api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": body,
                    "parse_mode": "HTML",
                    "reply_markup": keyboard,
                },
            )
        else:
            from navig.telegram import card_transport  # noqa: PLC0415

            card, keyboard = todo_actions.view_card("all")
            sent = await card_transport.send_card(self, chat_id, card, keyboard=keyboard)
        # A freshly captured task with a date needs its reminders scheduling, and the
        # chat we just answered in is where they should arrive. Doing it here rather
        # than inside `capture()` keeps that function usable from the CLI and the agent
        # tools, which have no chat to deliver to.
        if argument and created is not None and created.get("due_at"):
            from navig.pim.clock import local_now
            from navig.pim.reminders import reschedule
            from navig.store.board import get_board_store

            try:
                reschedule(
                    get_board_store(),
                    created,
                    # The SENDER, not the chat: a reminder is cancelled by (id,
                    # user_id), and the todo buttons cancel with the tapping user.
                    # In a group the chat id is negative and matches nobody.
                    user_id=int(user_id or chat_id),
                    chat_id=int(chat_id),
                    now=local_now(),
                )
            except Exception:  # noqa: BLE001 - the task is saved; a reminder is not worth losing it
                logger.exception("todo: could not schedule reminders for %s", created.get("id"))
        return sent

    async def _handle_habit_stats(self, chat_id: int, text: str = "", **_: Any) -> None:
        """Habit progress in chat (/stats [7|14|all])."""
        from datetime import date as _date

        from navig.spaces import habit_tracker
        from navig.telegram import habit_actions

        arg = (text or "").split(" ", 1)[1].strip().lower() if " " in (text or "") else ""
        days = 0 if arg in ("all", "0") else (int(arg) if arg.isdigit() else 7)

        body, keyboard = habit_actions.build_stats(
            habit_tracker.resolve_target(chat_id), _date.today(), days
        )
        await self.send_message(chat_id, body, parse_mode="HTML", keyboard=keyboard)

    async def _handle_habit_card(self, chat_id: int, **_: Any) -> None:
        """Send today's check-in card on demand (/card).

        The scheduled cards are the system; this is for the moment you have just
        done something and want to mark it while it is true, rather than waiting
        for 22:15 and trying to remember.
        """
        from datetime import date as _date

        from navig.spaces import habit_tracker
        from navig.telegram import habit_actions

        path = habit_tracker.resolve_target(chat_id)
        day = _date.today().isoformat()
        body, keyboard = habit_actions.build_card(path, day)
        sent = await self._api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": body,
                "parse_mode": "HTML",
                "reply_markup": keyboard,
            },
        )
        # Remember it, or the end-of-day close would edit an older card and this
        # one would keep live buttons on a day that is already settled.
        habit_tracker.remember_target(
            chat_id, path, message_id=((sent or {}).get("result") or {}).get("message_id"), day=day
        )

    async def _status_snapshot(self, chat_id: int, user_id: int = 0) -> dict:
        """Gather everything the /status card (and its detail cards) render.

        The data collection lives in :mod:`navig.telegram.status_card` so it can be
        tested without Telegram, and so the Genesis / Brain-unify / self-aware
        initiatives each feed the card from their own artifact instead of the card
        growing three more inline blocks.
        """
        from navig.spaces import get_default_space
        from navig.telegram import status_card

        if hasattr(self, "_get_user_tier_pref"):
            tier = self._get_user_tier_pref(chat_id, user_id)
        else:
            tier = (getattr(self, "_user_model_prefs", {}) or {}).get(user_id, "")
        try:
            from navig.personas.store import get_active_persona

            persona = get_active_persona(user_id, chat_id) or "default"
        except Exception:  # noqa: BLE001 — a persona store hiccup costs the name only
            persona = "default"
        return status_card.collect(
            int(chat_id),
            int(user_id),
            space=get_default_space(),
            tier=tier or "auto",
            persona=persona,
        )

    async def _handle_status(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
    ) -> None:
        """Session dashboard for the current user — context, brain, genesis, work (/status)."""
        from navig.telegram import status_card

        try:
            snapshot = await self._status_snapshot(chat_id, user_id)
            text = status_card.render(snapshot)
            nav_keyboard = status_card.keyboard(snapshot)
        except Exception as exc:  # noqa: BLE001 — the card must still answer
            logger.warning("status card render failed: %s", exc)
            text = (
                f"{status_card.CARD_HEADER}\n"
                + _tr("tg.cmd.snapshot_unavailable")
            )
            nav_keyboard = [[{"text": _tr("status.button.refresh"), "callback_data": "nav:open:status"}]]

        # ── Deliver ───────────────────────────────────────────────────────────
        if message_id:
            await self.edit_message(
                chat_id,
                message_id,
                text,
                parse_mode="HTML",
                keyboard=nav_keyboard,
            )
            return

        # Fresh send tagged `system` (an EDIT refreshes an already-tagged message
        # — edits are never recorded, so nothing extra happens there).
        from navig.telegram import chat_tidy

        with chat_tidy.routine("system"):
            await self.send_command_output(
                chat_id,
                text,
                command="status",
                ai_hint="Session and system snapshot. Preserve every name, percentage, count, and timestamp exactly.",
                parse_mode="HTML",
                keyboard=nav_keyboard,
            )

    async def _handle_status_detail(
        self,
        chat_id: int,
        user_id: int = 0,
        *,
        kind: str = "brain",
        message_id: int | None = None,
    ) -> None:
        """One detail card behind the /status buttons: brain | genesis | self."""
        from navig.telegram import status_card

        try:
            snapshot = await self._status_snapshot(chat_id, user_id)
            text = status_card.render_detail(kind, snapshot)
        except Exception as exc:  # noqa: BLE001 — a detail card may never wedge a chat
            logger.warning("status detail %r failed: %s", kind, exc)
            text = _tr("tg.cmd.card_read_failed", kind=kind)
        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.status_refresh"), "callback_data": "nav:open:status"},
                {"text": _tr("status.button.home"), "callback_data": "nav:home"},
            ]
        ]
        if message_id:
            await self.edit_message(chat_id, message_id, text, parse_mode="HTML", keyboard=keyboard)
            return
        await self.send_message(chat_id, text, parse_mode="HTML", keyboard=keyboard)

    async def _handle_status_fix_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        user_id: int,
    ) -> None:
        """Execute one readiness recovery command selected from Telegram /status."""
        issue_code = cb_data.split(":", 1)[1].strip() if ":" in cb_data else ""
        if not issue_code:
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": _tr("tg.cmd.toast.setup_invalid"),
                    "show_alert": False,
                },
            )
            return

        try:
            from navig.commands.init import get_init_status_payload

            payload = get_init_status_payload()
            readiness = payload.get("readiness", {}) if isinstance(payload, dict) else {}
            issues = readiness.get("issues", []) if isinstance(readiness, dict) else []
        except Exception:
            issues = []

        selected = None
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            if str(issue.get("code") or "").strip() == issue_code:
                selected = issue
                break

        if not selected:
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": _tr("tg.cmd.toast.setup_resolved"),
                    "show_alert": False,
                },
            )
            return

        command = str(selected.get("command") or "").strip()
        if not command:
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": _tr("tg.cmd.toast.setup_no_command"),
                    "show_alert": False,
                },
            )
            return

        navig_cmd = command
        if navig_cmd.lower().startswith("navig "):
            navig_cmd = navig_cmd[6:]

        in_flight = getattr(self, "_status_fix_inflight", None)
        if not isinstance(in_flight, set):
            in_flight = set()
            self._status_fix_inflight = in_flight

        inflight_key = (int(chat_id), int(user_id), issue_code)
        if inflight_key in in_flight:
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": _tr("tg.cmd.toast.setup_running"),
                    "show_alert": False,
                },
            )
            return

        in_flight.add(inflight_key)

        await self._api_call(
            "answerCallbackQuery",
            {
                "callback_query_id": cb_id,
                "text": _tr("tg.cmd.toast.setup_start"),
                "show_alert": False,
            },
        )
        try:
            await self._handle_cli_command(chat_id, user_id, {}, navig_cmd)
        finally:
            in_flight.discard(inflight_key)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.setup_fix_done"),
                parse_mode=None,
                keyboard=[
                    [{"text": _tr("tg.cmd.btn.refresh_status"), "callback_data": "nav:open:status"}],
                ],
            )

    def _runtime_state_with_context(
        self,
        user_id: int,
        chat_id: int,
        context: dict[str, Any],
    ) -> None:
        from navig.store.runtime import get_runtime_store

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        store.set_ai_state(
            user_id=user_id,
            chat_id=chat_id,
            mode=state.get("mode") or "active",
            persona=state.get("persona"),  # None keeps the stored persona
            context=context,
        )

    @staticmethod
    def _mark_chat_onboarding_step(step_id: str) -> None:
        try:
            from navig.commands.init import mark_chat_onboarding_step_completed

            mark_chat_onboarding_step_completed(step_id)
        except (ImportError, AttributeError, TypeError, ValueError):
            logger.debug("Failed to mark chat onboarding step: %s", step_id)

    @staticmethod
    def _is_cli_command_success(response: str) -> bool:
        txt = str(response or "")
        if not txt.strip():
            return False
        if "Command exited with code:" not in txt:
            return True
        import re

        match = re.search(r"Command exited with code:\s*(\d+)", txt)
        if not match:
            return False
        return int(match.group(1)) == 0

    @staticmethod
    def _has_host_connectivity_confirmation(response: str) -> bool:
        import re

        txt = str(response or "")
        if not txt.strip():
            return False

        patterns = (
            r"\bconnect(?:ed|ivity)?\b",
            r"\breachable\b",
            r"\bssh\s+(?:ok|success|connected)\b",
            r"\bhost\s+test\s+(?:passed|ok|successful)\b",
            r"\bconnectivity\s+(?:verified|confirmed|ok|successful)\b",
        )
        return any(re.search(pattern, txt, flags=re.IGNORECASE) for pattern in patterns)

    def _bootstrap_space_docs(self, space: str, space_path: Path) -> None:
        space_path.mkdir(parents=True, exist_ok=True)

        vision = space_path / "VISION.md"
        if not vision.exists():
            atomic_write_text(
                vision,
                f"---\ngoal: {space} goals\n---\n\n# {space.title()} Vision\n\n",
            )

        roadmap = space_path / "ROADMAP.md"
        if not roadmap.exists():
            atomic_write_text(roadmap, "# Roadmap\n\n")

        current_phase = space_path / "CURRENT_PHASE.md"
        if not current_phase.exists():
            atomic_write_text(
                current_phase,
                "---\ncompletion_pct: 0\n---\n\n# Current Phase\n\n",
            )

    async def _handle_plans_cmd(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """The spaces board as a card — one row per space, its bar in its own column."""
        from navig.commands.plans import collect_spaces_progress
        from navig.commands.space import get_active_space
        from navig.telegram import card_transport, chat_tidy, plans_card

        try:
            spaces = collect_spaces_progress()
        except Exception as exc:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.spaces_progress_failed", error=html.escape(str(exc))),
                parse_mode="HTML",
            )
            return

        card = plans_card.spaces_card(
            spaces=spaces,
            active=get_active_space(),
            buttons=plans_card.nav_rows(message_id=bool(message_id)),
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        # Fresh send tagged `system` — swept the next morning like the other status cards
        # (the edit path above records nothing).
        with chat_tidy.routine("system"):
            sent = await card_transport.send_card(self, chat_id, card)
        # Only the fresh-send path pins: the edit path re-renders a message that is already
        # whatever it was, so pinning there would re-pin on every press.
        await TelegramCommandsMixin._auto_pin_plans(self, chat_id, user_id, sent)

    async def _handle_plan_cmd(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """Record a plan goal in the active space, answered as a card.

        Three outcomes, three cards: no argument (usage with an ordered example list), the
        goal landed (a Space/Goal sheet), and the duplicate (a callout, because nothing was
        written). Anything else is a real failure and stays a plain error with the reason.
        """
        from navig.telegram import card_transport, plans_card

        raw = (text or "").strip()
        arg = raw[len("/plan") :].strip() if raw.lower().startswith("/plan") else raw

        if not arg:
            card = plans_card.goal_usage_card(buttons=plans_card.nav_rows(message_id=False))
            await card_transport.send_card(self, chat_id, card)
            return

        from navig.commands.space import get_active_space

        active = get_active_space()
        outcome = "added"
        resolved_space = ""
        error_text = ""
        try:
            # Replicate plans_add logic directly (Typer CLI fn cannot be called programmatically)
            import os

            from navig.commands.plans import (
                _ensure_baseline_files,
                _insert_under_section,
                _plans_dir,
                _target_plan_file,
            )
            from navig.spaces.contracts import normalize_space_name

            plans_dir = _plans_dir(None)
            _ensure_baseline_files(plans_dir)
            resolved_space = normalize_space_name(active)
            target_file = _target_plan_file(plans_dir, "DEV_PLAN.md")
            target_file.parent.mkdir(parents=True, exist_ok=True)
            if not target_file.exists():
                target_file.write_text("# Plan\n\n## Added Goals\n", encoding="utf-8")

            entry = f"- [ ] [{resolved_space}] {arg.strip()}"
            existing = target_file.read_text(encoding="utf-8")
            if entry in existing:
                outcome = "duplicate"
            else:
                updated = _insert_under_section(existing, "## Added Goals", entry)
                _tmp = target_file.parent / (target_file.name + ".tmp")
                _tmp.write_text(updated, encoding="utf-8")
                os.replace(_tmp, target_file)
        except Exception as exc:
            outcome = "failed"
            error_text = str(exc)

        if outcome == "failed":
            await self.send_message(
                chat_id,
                _tr("tg.cmd.goal_add_failed", error=html.escape(error_text)),
                parse_mode="HTML",
            )
            return

        actions = [
            [
                (plans_card._label("plan.card.view"), "nav:cmd:/plans", "primary"),
                (plans_card._label("plan.card.another"), "nav:cmd:/plan", None),
            ]
        ]
        if outcome == "duplicate":
            card = plans_card.goal_duplicate_card(goal=arg, buttons=actions)
        else:
            card = plans_card.goal_added_card(
                space=resolved_space or active, goal=arg, buttons=actions
            )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_spaces(
        self, chat_id: int, user_id: int = 0, text: str = "", message_id: int | None = None
    ) -> None:
        # Quick-switch: "/spaces devops" delegates directly to /space
        arg = command_args(text) if bare_command(text) == "spaces" else ""
        if arg:
            await self._handle_space(chat_id=chat_id, user_id=user_id, text=f"/space {arg}")
            return

        from navig.commands.space import get_active_space
        from navig.spaces.contracts import CANONICAL_SPACES

        active = get_active_space()
        lines = [
            _tr("tg.cmdx.spaces.title"),
            _tr("tg.cmdx.spaces.active", name=html.escape(active)),
            "",
            _tr("tg.cmdx.spaces.tap"),
        ]
        for _sp_name in CANONICAL_SPACES:
            _marker = "\u25b8 " if _sp_name == active else "  "
            lines.append(f"{_marker}<code>{html.escape(_sp_name)}</code>")

        # Build 2-column grid of space buttons
        space_buttons: list[dict] = []
        for name in CANONICAL_SPACES:
            label = ("\u25b8 " if name == active else "") + name
            space_buttons.append({"text": label, "callback_data": f"nav:space:{name}"})
        rows: list[list[dict]] = []
        for i in range(0, len(space_buttons), 2):
            rows.append(space_buttons[i : i + 2])

        keyboard = rows + [
            [
                {"text": _tr("tg.cmd.btn.intake"), "callback_data": "nav:open:intake"},
                {"text": _tr("tg.cmd.btn.plans_map"), "callback_data": "nav:cmd:/plans"},
            ],
        ]
        if message_id:
            keyboard.append(
                [
                    {"text": _tr("tg.cmd.btn.back"), "callback_data": "nav:back"},
                    {"text": _tr("status.button.home"), "callback_data": "nav:home"},
                ]
            )
            await self.edit_message(
                chat_id, message_id, "\n".join(lines), parse_mode="HTML", keyboard=keyboard
            )
            return
        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML", keyboard=keyboard)

    async def _handle_space(self, chat_id: int, user_id: int, text: str = "") -> None:
        from navig.commands.space import _set_active_space, _spaces_dir
        from navig.spaces.contracts import normalize_space_name, validate_space_name
        from navig.spaces.kickoff import build_space_kickoff

        raw = (text or "").strip()
        arg = raw[len("/space") :].strip() if raw.lower().startswith("/space") else ""
        if not arg:
            await self._handle_spaces(chat_id)
            return

        if not validate_space_name(arg):
            await self.send_message(
                chat_id,
                _tr("tg.cmd.space_unknown"),
                parse_mode="HTML",
            )
            return

        selected = normalize_space_name(arg)
        space_path = _spaces_dir() / selected
        TelegramCommandsMixin._bootstrap_space_docs(self, selected, space_path)
        _set_active_space(selected)

        kickoff = build_space_kickoff(selected, space_path, cwd=Path.cwd(), max_items=3)
        lines = [
            _tr("tg.cmdx.spaces.active_space", name=html.escape(selected)),
            _tr("tg.cmdx.spaces.goal", goal=html.escape(kickoff.goal)),
        ]
        if kickoff.actions:
            lines.append("")
            lines.append(_tr("tg.cmdx.spaces.top_actions"))
            for index, action in enumerate(kickoff.actions, start=1):
                lines.append(f"{index}. {html.escape(action)}")
        else:
            lines.append("")
            lines.append(_tr("tg.cmdx.spaces.no_actions"))
            lines.append(_tr("tg.cmdx.spaces.run_intake"))

        from navig.store.runtime import get_runtime_store

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        continuation = dict(context.get("continuation") or {})
        continuation["space"] = selected
        context["continuation"] = continuation
        self._runtime_state_with_context(user_id, chat_id, context)

        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.intake"), "callback_data": "nav:open:intake"},
                {"text": _tr("tg.cmd.btn.add_goal_note"), "callback_data": "nav:open:plan"},
            ],
            [
                {"text": _tr("tg.cmd.btn.all_spaces"), "callback_data": "nav:cmd:/spaces"},
                {"text": _tr("tg.cmd.btn.plans_list"), "callback_data": "nav:cmd:/plans"},
            ],
        ]
        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML", keyboard=keyboard)

    @staticmethod
    def _append_markdown_section(path: Path, heading: str, lines: list[str]) -> None:
        existing = ""
        if path.exists():
            existing = path.read_text(encoding="utf-8")
            if existing and not existing.endswith("\n"):
                existing += "\n"
        content = existing + f"\n## {heading}\n\n" + "\n".join(lines) + "\n"
        _tmp_path: Path | None = None
        try:
            _fd, _tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
            _tmp_path = Path(_tmp)
            with os.fdopen(_fd, "w", encoding="utf-8") as _fh:
                _fh.write(content)
            os.replace(_tmp_path, path)
            _tmp_path = None
        finally:
            if _tmp_path is not None:
                _tmp_path.unlink(missing_ok=True)

    def _apply_intake_to_space_docs(self, space: str, answers: dict[str, str]) -> Path:
        from navig.commands.space import _spaces_dir

        space_path = _spaces_dir() / space
        TelegramCommandsMixin._bootstrap_space_docs(self, space, space_path)
        date_label = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        vision = space_path / "VISION.md"
        TelegramCommandsMixin._append_markdown_section(
            vision,
            f"Intake {date_label}",
            [
                f"- Goal (30d): {answers.get('goal', '')}",
                f"- Biggest constraint: {answers.get('constraint', '')}",
                f"- Assumption to challenge: {answers.get('assumption', '')}",
            ],
        )

        roadmap = space_path / "ROADMAP.md"
        TelegramCommandsMixin._append_markdown_section(
            roadmap,
            f"Intake {date_label}",
            [f"- Outcome target (tomorrow): {answers.get('horizon', '')}"],
        )

        phase = space_path / "CURRENT_PHASE.md"
        TelegramCommandsMixin._append_markdown_section(
            phase,
            f"Intake {date_label}",
            [
                f"- [ ] Execute: {answers.get('horizon', '')}",
                f"- [ ] Reduce constraint: {answers.get('constraint', '')}",
                f"- [ ] Validate assumption: {answers.get('assumption', '')}",
            ],
        )

        return space_path

    async def _handle_intake(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        from navig.commands.space import get_active_space
        from navig.spaces.contracts import normalize_space_name, validate_space_name
        from navig.store.runtime import get_runtime_store

        raw = (text or "").strip()
        arg = raw[len("/intake") :].strip() if raw.lower().startswith("/intake") else ""
        if arg.lower() in {"stop", "cancel"}:
            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            context = dict(state.get("context") or {})
            context["intake"] = {"active": False}
            self._runtime_state_with_context(user_id, chat_id, context)
            if message_id:
                await self.edit_message(
                    chat_id,
                    message_id,
                    _tr("tg.cmd.intake_cancelled"),
                    parse_mode=None,
                    keyboard=[[{"text": _tr("status.button.home"), "callback_data": "nav:home"}]],
                )
            else:
                await self.send_message(chat_id, _tr("tg.cmd.intake_cancelled"), parse_mode=None)
            return

        selected_space = get_active_space()
        if arg:
            if not validate_space_name(arg):
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.intake_unknown_space"),
                    parse_mode="HTML",
                )
                return
            selected_space = normalize_space_name(arg)

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        context["intake"] = {
            "active": True,
            "space": selected_space,
            "step": 0,
            "answers": {},
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self._runtime_state_with_context(user_id, chat_id, context)

        first_question = _tr(TelegramCommandsMixin._INTAKE_QUESTIONS[0][1])
        text_payload = (
            _tr(
                "tg.cmd.intake_started",
                space=html.escape(selected_space),
                question=first_question,
            )
        )
        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.back"), "callback_data": "nav:back"},
                {"text": _tr("tg.cmd.btn.cancel_x"), "callback_data": "nav:cancel"},
            ],
        ]
        if message_id:
            if (
                await self.edit_message(
                    chat_id, message_id, text_payload, parse_mode="HTML", keyboard=keyboard
                )
                is not None
            ):
                return
        sent = await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)
        if sent and isinstance(sent, dict):
            self._get_navigation_state(chat_id)["message_id"] = sent.get("message_id")

    async def _handle_intake_reply(self, chat_id: int, user_id: int, text: str) -> bool:
        from navig.spaces.kickoff import build_space_kickoff
        from navig.store.runtime import get_runtime_store

        if not text or text.strip().startswith("/"):
            return False

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        intake = dict(context.get("intake") or {})
        if not intake.get("active"):
            return False

        step = int(intake.get("step") or 0)
        answers = dict(intake.get("answers") or {})
        _IQ = TelegramCommandsMixin._INTAKE_QUESTIONS
        if step >= len(_IQ):
            context["intake"] = {"active": False}
            self._runtime_state_with_context(user_id, chat_id, context)
            return True

        key, _ = _IQ[step]
        answers[key] = text.strip()

        next_step = step + 1
        if next_step < len(_IQ):
            intake["step"] = next_step
            intake["answers"] = answers
            context["intake"] = intake
            self._runtime_state_with_context(user_id, chat_id, context)
            await self.send_message(chat_id, _tr(_IQ[next_step][1]), parse_mode=None)
            return True

        space = str(intake.get("space") or "life")
        space_path = self._apply_intake_to_space_docs(space, answers)
        kickoff = build_space_kickoff(space, space_path, cwd=Path.cwd(), max_items=3)

        context["intake"] = {
            "active": False,
            "space": space,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        self._runtime_state_with_context(user_id, chat_id, context)

        esc = html.escape
        parts = [
            _tr("tg.cmd.intake_done", space=esc(space)),
            "",
        ]
        if answers.get("goal"):
            parts += [_tr("tg.cmd.intake_goal_label"), f"  {esc(answers['goal'])}", ""]
        if answers.get("horizon"):
            parts += [_tr("tg.cmd.intake_horizon_label"), f"  {esc(answers['horizon'])}", ""]
        detail_pairs = []
        if answers.get("constraint"):
            detail_pairs.append(_tr("tg.cmd.intake_constraint", text=esc(answers["constraint"])))
        if answers.get("assumption"):
            detail_pairs.append(_tr("tg.cmd.intake_challenge", text=esc(answers["assumption"])))
        parts += detail_pairs
        if kickoff.actions:
            parts += ["", _tr("tg.cmd.intake_next_actions")]
            for idx, action in enumerate(kickoff.actions, start=1):
                parts.append(f"  {idx}. {esc(action)}")
        parts += [
            "",
            _tr("tg.cmd.intake_docs_updated"),
        ]
        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.briefing"), "callback_data": "nav:open:briefing"},
                {"text": _tr("tg.cmd.btn.plans_chart"), "callback_data": "nav:open:plans"},
            ],
            [
                {"text": _tr("tg.cmd.btn.spaces"), "callback_data": "nav:cmd:/spaces"},
                {"text": _tr("tg.cmd.btn.add_goal"), "callback_data": "nav:open:plan"},
            ],
        ]
        await self.send_message(chat_id, "\n".join(parts), parse_mode="HTML", keyboard=keyboard)
        return True

    def _detect_space_from_text(self, text: str) -> str | None:
        from navig.spaces.contracts import CANONICAL_SPACES, SPACE_ALIASES, normalize_space_name

        lowered = (text or "").lower()
        for name in CANONICAL_SPACES:
            if re.search(rf"\b{re.escape(name)}\b", lowered):
                return name

        for alias in SPACE_ALIASES:
            if re.search(rf"\b{re.escape(alias)}\b", lowered):
                return normalize_space_name(alias)

        for hint, mapped in TelegramCommandsMixin._NL_DOMAIN_HINTS.items():
            if re.search(rf"\b{re.escape(hint)}\b", lowered):
                return mapped
        return None

    def _infer_nl_space_intent(self, text: str) -> tuple[str | None, str | None]:
        lowered = (text or "").strip().lower()
        if not lowered or lowered.startswith("/"):
            return None, None

        detected_space = self._detect_space_from_text(lowered)
        has_switch_signal = any(verb in lowered for verb in TelegramCommandsMixin._NL_SWITCH_VERBS)
        has_intake_signal = any(verb in lowered for verb in TelegramCommandsMixin._NL_INTAKE_VERBS)

        if detected_space and has_switch_signal and not has_intake_signal:
            return "space", detected_space

        if detected_space and has_intake_signal:
            return "intake", detected_space

        if has_intake_signal and detected_space:
            return "intake", detected_space

        return None, None

    @staticmethod
    def _nl_phrase_aliases() -> dict[str, tuple[str, ...]]:
        return {
            "status": ("system status", "show status", "check status"),
            "help": ("help", "what can you do", "show commands"),
            "hosts": ("list hosts", "show hosts", "configured hosts"),
            "models": ("model routing", "show models", "routing table"),
            "providers": ("show providers", "provider hub"),
            "spaces": ("list spaces", "show spaces"),
            "myreminders": ("my reminders", "show reminders", "list reminders"),
            "cancelreminder": ("cancel reminder", "remove reminder"),
            "voiceon": ("enable voice", "turn voice on"),
            "voiceoff": ("disable voice", "turn voice off"),
            "restart": ("restart daemon", "restart service", "restart container"),
            "trace": ("show trace", "trace debug", "recent trace"),
            "briefing": ("daily briefing", "show briefing"),
            "ping": ("ping", "heartbeat", "alive check"),
            "weather": ("weather", "weather in"),
            "remindme": ("remind me", "set reminder"),
            "choice": ("choose between", "pick one", "make a choice"),
            "skill": ("run skill", "list skills", "skill list"),
            "deleted": (
                "what was deleted",
                "what got deleted",
                "deleted messages",
                "recent deletions",
                "show deleted",
            ),
            "sweep": (
                "sweep chats",
                "check for deletions",
                "scan for deletions",
                "check deleted messages",
            ),
            "blocked": (
                "who blocked me",
                "who has blocked me",
                "am i blocked",
                "blocked me",
                "block evidence",
            ),
            "blockcheck": ("check block evidence", "check who blocked me"),
            "db": ("list databases", "show databases"),
            "kill": (
                "kill",
                "kill all",
                "kill the",
                "kill any",
                "kill every",
                "terminate",
                "stop all",
                "close all",
                "shut down",
                "shutdown processes",
                "clear chrome tabs",
                "kill chrome tabs",
                "close chrome tabs",
                "kill node",
                "kill python",
                "kill powershell",
            ),
        }

    def _extract_nl_args(self, raw_text: str, phrase: str) -> str:
        match = re.search(re.escape(phrase), raw_text, flags=re.IGNORECASE)
        if not match:
            return ""
        tail = raw_text[match.end() :].strip()
        tail = re.sub(r"^(for|to|with|in|on)\s+", "", tail, flags=re.IGNORECASE)
        return tail.strip(" .,!?:;")

    def _resolve_nl_command_intent(self, text: str) -> dict[str, Any] | None:
        lowered = (text or "").strip().lower()
        if not lowered or lowered.startswith("/"):
            return None

        has_trigger = any(
            re.search(rf"\b{re.escape(w)}\b", lowered)
            for w in TelegramCommandsMixin._NL_COMMAND_TRIGGERS
        )
        alias_map = self._nl_phrase_aliases()

        best: dict[str, Any] | None = None
        candidates: list[dict[str, Any]] = []

        for entry in _iter_unique_registry():
            command = entry.command
            if command in TelegramCommandsMixin._NL_SNIFF_ONLY:
                continue
            # A switched-off command must not win (or tie) a natural-language match:
            # resolving it here is how a disabled extension ran from free text.
            if not command_is_live(command, entry.category):
                continue
            phrases = {command, command.replace("_", " ")}
            phrases.update(alias_map.get(command, ()))

            for phrase in sorted(phrases, key=len, reverse=True):
                if not phrase:
                    continue
                if not re.search(rf"\b{re.escape(phrase)}\b", lowered):
                    continue

                starts = lowered.startswith(phrase)
                # These commands overlap with common English prepositions/words.
                # Without an explicit trigger verb ("show", "check", etc.) they
                # must ONLY match when the message starts with the command name.
                # E.g. "tell me about X" ≠ /about, but "show about" = /about.
                _NL_STARTS_ONLY = {"about"}
                if command in _NL_STARTS_ONLY and not starts and not has_trigger:
                    continue
                if (
                    command in TelegramCommandsMixin._NL_AMBIGUOUS_COMMANDS
                    and not starts
                    and not has_trigger
                ):
                    continue

                args = self._extract_nl_args(text, phrase)
                score = len(phrase) + (4 if starts else 0) + (1 if has_trigger else 0)

                candidate = {
                    "command": command,
                    "args": args,
                    "risk": (
                        "risky" if command in TelegramCommandsMixin._NL_RISKY_COMMANDS else "safe"
                    ),
                    "usage": entry.usage or f"/{command}",
                    "score": score,
                }
                candidates.append(candidate)
                if not best or score > int(best.get("score", 0)):
                    best = candidate

        if not best:
            return None

        # If top two commands tie, ask user to choose instead of guessing.
        ranked = sorted(candidates, key=lambda x: int(x.get("score", 0)), reverse=True)
        if len(ranked) > 1:
            first = ranked[0]
            second = ranked[1]
            if int(first.get("score", 0)) == int(second.get("score", 0)) and str(
                first.get("command") or ""
            ) != str(second.get("command") or ""):
                return {
                    "ambiguous": True,
                    "candidates": [first, second, *ranked[2:4]],
                }

        command = str(best.get("command") or "")
        args = str(best.get("args") or "")
        if command in TelegramCommandsMixin._NL_REQUIRED_ARGS_COMMANDS and not args:
            best["missing_args"] = True
        return best

    # Stopwords that must NOT contribute to NL-command overlap scoring.
    # Without this filter, "tell me best joke" would overlap "me" with the
    # `/remindme` alias "remind me" → score=1 → false-positive suggestion
    # → the user's joke request gets intercepted before it reaches the LLM.
    _NL_STOPWORDS: frozenset[str] = frozenset(
        {
            "a",
            "an",
            "the",
            "i",
            "me",
            "my",
            "we",
            "us",
            "our",
            "you",
            "your",
            "he",
            "she",
            "it",
            "they",
            "them",
            "their",
            "to",
            "of",
            "in",
            "on",
            "at",
            "for",
            "with",
            "by",
            "from",
            "is",
            "am",
            "are",
            "was",
            "were",
            "be",
            "been",
            "being",
            "do",
            "does",
            "did",
            "have",
            "has",
            "had",
            "and",
            "or",
            "but",
            "if",
            "so",
            "as",
            "that",
            "this",
            "these",
            "those",
            "what",
            "which",
            "who",
            "whom",
            "whose",
            "when",
            "where",
            "why",
            "how",
            "yes",
            "no",
            "ok",
            "okay",
            "please",
            "thanks",
            "thank",
            "hi",
            "hey",
            "hello",
            "yo",
        }
    )

    def _suggest_nl_commands(self, text: str, limit: int = 3) -> list[dict[str, str]]:
        lowered = (text or "").lower()
        tokens = set(re.findall(r"[a-z0-9_]+", lowered))
        # Drop stopwords from BOTH sides of the overlap so common chat
        # words don't trigger command suggestions. Access via the class
        # rather than `self` because TelegramChannel forwards into this
        # mixin without inheriting from it (see telegram.py:4073), so a
        # plain `self._NL_STOPWORDS` lookup raises AttributeError.
        stopwords = TelegramCommandsMixin._NL_STOPWORDS
        meaningful = tokens - stopwords
        alias_map = self._nl_phrase_aliases()
        scored: list[tuple[int, str, str]] = []

        for entry in _iter_unique_registry(visible_only=True):
            command = entry.command
            # Never SUGGEST a command the user cannot run — a natural-language
            # hint pointing at a switched-off feature is worse than no hint.
            if not command_is_live(command, entry.category):
                continue
            usage = entry.usage or f"/{command}"
            phrases = {command, command.replace("_", " ")}
            phrases.update(alias_map.get(command, ()))

            score = 0
            for phrase in phrases:
                p_tokens = set(re.findall(r"[a-z0-9_]+", phrase.lower()))
                if not p_tokens:
                    continue
                p_meaningful = p_tokens - stopwords
                overlap = len(meaningful & p_meaningful)
                if overlap:
                    score = max(score, overlap)
                # Only award the substring bonus when the phrase is present as a
                # complete word (not as a prefix/suffix inside another word).
                # e.g. "run" must NOT match inside "blade runner".
                if phrase and re.search(
                    r"(?<![a-z0-9_])" + re.escape(phrase.lower()) + r"(?![a-z0-9_])",
                    lowered,
                ):
                    score = max(score, 3)

            # Require a real signal: either two meaningful overlapping tokens
            # OR a verbatim phrase substring. Single-token noise stays out.
            if score >= 2:
                scored.append((score, command, usage))

        scored.sort(key=lambda row: (-row[0], row[1]))
        suggestions = [{"command": c, "usage": u} for _, c, u in scored[:limit]]
        return suggestions

    def _nl_command_keyboard(
        self,
        commands: list[dict[str, Any]],
        *,
        limit: int = 3,
    ) -> list[list[dict[str, str]]]:
        rows: list[list[dict[str, str]]] = []
        for item in commands[:limit]:
            command = str(item.get("command") or "").strip().lower()
            usage = str(item.get("usage") or f"/{command}").strip()
            if not command:
                continue
            rows.append(
                [
                    {
                        "text": f"▶ {usage}",
                        "callback_data": f"nl_pick:{command}",
                    }
                ]
            )
        if rows:
            rows.append([{"text": _tr("tg.cmd.btn.cancel_stop"), "callback_data": "nl_cancel", "style": "danger"}])
        return rows

    async def _queue_nl_risky_command_confirmation(
        self,
        chat_id: int,
        user_id: int,
        command: str,
        args: str,
    ) -> None:
        from navig.store.runtime import get_runtime_store

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        pending_id = datetime.now(timezone.utc).isoformat()
        context["nl_pending"] = {
            "active": True,
            "id": pending_id,
            "intent": "command",
            "kind": "command",
            "command": command,
            "args": args,
            "created_at": pending_id,
        }
        self._runtime_state_with_context(user_id, chat_id, context)

        preview = f"/{command}" + (f" {args}" if args else "")
        await self.send_message(
            chat_id,
            _tr("tg.cmd.risky_action", preview=preview),
            parse_mode="HTML",
            keyboard=[
                [
                    {"text": _tr("tg.cmd.btn.yes_now"), "callback_data": "nl_yes", "style": "success"},
                    {"text": _tr("tg.cmd.btn.cancel_stop"), "callback_data": "nl_cancel", "style": "danger"},
                ]
            ],
        )

    async def _handle_nl_command_pick(
        self,
        chat_id: int,
        user_id: int,
        command: str,
    ) -> str:
        cmd = (command or "").strip().lower()
        entry = next((e for e in _iter_unique_registry() if e.command == cmd), None)
        if not cmd or not entry:
            await self.send_message(chat_id, _tr("tg.cmd.cmd_unavailable"), parse_mode=None)
            return _tr("tg.cmdx.nl.unavailable")

        usage = entry.usage or f"/{cmd}"
        if cmd in TelegramCommandsMixin._NL_REQUIRED_ARGS_COMMANDS:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.needs_args", usage=usage),
                parse_mode="HTML",
            )
            return _tr("tg.cmdx.nl.needs_args")

        if cmd in TelegramCommandsMixin._NL_RISKY_COMMANDS:
            await self._queue_nl_risky_command_confirmation(
                chat_id=chat_id,
                user_id=user_id,
                command=cmd,
                args="",
            )
            return _tr("tg.cmdx.nl.confirm")

        await self._execute_nl_registry_command(
            chat_id=chat_id,
            user_id=user_id,
            command=cmd,
            args="",
            text=f"/{cmd}",
        )
        return _tr("tg.cmdx.nl.running", cmd=cmd)

    async def _execute_nl_registry_command(
        self,
        chat_id: int,
        user_id: int,
        command: str,
        args: str,
        text: str,
        *,
        is_group: bool = False,
        username: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        import inspect

        cmd = (command or "").strip().lower()
        if not cmd:
            return

        business_chat_only = {"kick", "mute", "unmute", "search"}
        if cmd in business_chat_only:
            if not is_group:
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.business_only"),
                    parse_mode=None,
                )
                return
            if hasattr(self, "_is_group_admin") and not await self._is_group_admin(
                chat_id, user_id
            ):
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.admin_required"),
                    parse_mode=None,
                )
                return

        slash_text = f"/{cmd}" + (f" {args}" if args else "")

        entry = next((e for e in _iter_unique_registry() if e.command == cmd), None)
        if not entry or not command_is_live(entry.command, entry.category):
            await self.send_message(chat_id, _tr("tg.cmd.cmd_unavailable"), parse_mode=None)
            return

        if entry.handler:
            method = getattr(self, entry.handler, None)
            if method is not None:
                call_ctx = {
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "username": username,
                    "metadata": metadata or {},
                    "is_group": is_group,
                    "text": slash_text,
                }
                try:
                    sig = inspect.signature(method)
                    kwargs = {k: v for k, v in call_ctx.items() if k in sig.parameters}
                except (ValueError, TypeError):
                    kwargs = {"chat_id": chat_id}
                await method(**kwargs)
                return

        navig_cmd = self._match_cli_command(slash_text)
        if navig_cmd:
            await self._handle_cli_command(chat_id, user_id, metadata or {}, navig_cmd)
            return

        await self.send_message(
            chat_id,
            _tr("tg.cmd.nl_not_executable", cmd=cmd),
            parse_mode="HTML",
        )

    async def _handle_natural_language_request(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        is_group: bool = False,
        username: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        from navig.agent import message_brief
        from navig.store.runtime import get_runtime_store

        # Decision-model brief (shadow-only): record what each check below decided.
        _brief_msg = (metadata or {}).get("message_id")

        # Settings-change intents (focus mode, model tier) — apply the change
        # and reply directly, replacing the deleted /mode /big /small /coder
        # /auto commands. Falls through silently when no pattern matches.
        try:
            from navig.gateway.channels.nl_settings_intents import (
                try_handle_settings_intent,
            )

            _settings_hit = await try_handle_settings_intent(text, chat_id, user_id, self)
            message_brief.note(
                chat_id, _brief_msg, "settings_intent", "yes" if _settings_hit else "no"
            )
            if _settings_hit:
                return True
        except Exception as _settings_exc:
            logger.debug("nl_settings intent dispatch skipped: %s", _settings_exc)

        intent, space = self._infer_nl_space_intent(text)
        message_brief.note(
            chat_id,
            _brief_msg,
            "space_intent",
            ("switch" if intent == "space" else intent) if (intent and space) else "none",
        )
        if intent and space:
            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            context = dict(state.get("context") or {})
            pending_id = datetime.now(timezone.utc).isoformat()
            context["nl_pending"] = {
                "active": True,
                "id": pending_id,
                "intent": intent,
                "space": space,
                "created_at": pending_id,
            }
            self._runtime_state_with_context(user_id, chat_id, context)

            # The two answers this prompt accepts are the whole point of it, so they go
            # in the bubble instead of under it.
            try:
                from navig.telegram import card_transport, nl_card  # noqa: PLC0415

                _intent = nl_card.intent_card(intent=intent, space=space, delay=3)
                await card_transport.send_card(
                    self, chat_id, _intent, keyboard=_intent.keyboard()
                )
            except Exception as _intent_exc:  # noqa: BLE001 — the words still get through
                logger.debug("nl intent card skipped: %s", _intent_exc)
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.nl_detected", intent=intent, space=space),
                    parse_mode="HTML",
                    keyboard=[
                        [
                            {"text": _tr("tg.cmd.btn.yes_now"), "callback_data": "nl_yes", "style": "success"},
                            {"text": _tr("tg.cmd.btn.cancel_stop"), "callback_data": "nl_cancel", "style": "danger"},
                        ]
                    ],
                )
            spawn(
                self._execute_nl_pending_after_delay(
                    chat_id=chat_id,
                    user_id=user_id,
                    pending_id=pending_id,
                    delay_seconds=3,
                )
            )
            return True

        # ── "send me the X prompt" → the prompt library (only on a real match) ──
        try:
            from navig.telegram import prompt_actions

            _prompt_hit = await prompt_actions.try_handle_free_text(
                self, chat_id, text, reply_to_message_id=(metadata or {}).get("message_id")
            )
        except Exception as _prompt_exc:  # noqa: BLE001 — never block the LLM path
            logger.debug("prompt sniff skipped: %s", _prompt_exc)
            _prompt_hit = False
        if _prompt_hit:
            return True

        # ── Multilingual reminder short-circuit (runs before English-only alias map) ──
        reminder_pseudo = self._sniff_reminder_intent(text)
        message_brief.note(chat_id, _brief_msg, "reminder", "yes" if reminder_pseudo else "no")
        if reminder_pseudo:
            await self._handle_remindme(chat_id, user_id, reminder_pseudo)
            return True

        resolved = self._resolve_nl_command_intent(text)
        if not resolved:
            # No confident command match -> fall through to the
            # conversational LLM (return False). We deliberately do NOT show
            # a "did you mean /x?" wall here: natural questions like "tell me
            # more about the movie" were getting hijacked by a single fuzzy
            # keyword overlap ("about" -> /about) and answered with a command
            # menu instead of a real reply. Genuine slash commands have their
            # own dispatcher; bare natural language belongs to the LLM.
            return False
        if resolved.get("ambiguous"):
            candidates = list(resolved.get("candidates") or [])[:3]
            if candidates:
                try:
                    from navig.telegram import card_transport, nl_card  # noqa: PLC0415

                    _ambiguous = nl_card.ambiguous_card(candidates=candidates, query=text)
                    await card_transport.send_card(
                        self, chat_id, _ambiguous, keyboard=_ambiguous.keyboard()
                    )
                    return True
                except Exception as _amb_exc:  # noqa: BLE001 — fall back to the words
                    logger.debug("nl ambiguous card skipped: %s", _amb_exc)
                lines = [
                    _tr("tg.cmdx.nl.multiple"),
                    _tr("tg.cmdx.nl.tap_to_run"),
                    "",
                    _tr("tg.cmdx.nl.pick_one"),
                ]
                for candidate in candidates:
                    usage = str(candidate.get("usage") or f"/{candidate.get('command')}")
                    lines.append(f"• <code>{usage}</code>")
                await self.send_message(
                    chat_id,
                    "\n".join(lines),
                    parse_mode="HTML",
                    keyboard=self._nl_command_keyboard(candidates, limit=3),
                )
                return True
            return False

        command = str(resolved.get("command") or "")
        args = str(resolved.get("args") or "")
        usage = str(resolved.get("usage") or f"/{command}")

        if resolved.get("missing_args"):
            try:
                from navig.telegram import card_transport, nl_card  # noqa: PLC0415

                _missing = nl_card.missing_args_card(
                    command=command,
                    usage=usage,
                    description=str(resolved.get("description") or ""),
                )
                await card_transport.send_card(
                    self, chat_id, _missing, keyboard=_missing.keyboard()
                )
                return True
            except Exception as _miss_exc:  # noqa: BLE001 — fall back to the words
                logger.debug("nl missing-args card skipped: %s", _miss_exc)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.nl_needs_args", command=command, usage=usage),
                parse_mode="HTML",
            )
            return True

        if str(resolved.get("risk") or "safe") == "risky":
            await self._queue_nl_risky_command_confirmation(
                chat_id=chat_id,
                user_id=user_id,
                command=command,
                args=args,
            )
            return True

        await self._execute_nl_registry_command(
            chat_id=chat_id,
            user_id=user_id,
            command=command,
            args=args,
            text=text,
            is_group=is_group,
            username=username,
            metadata=metadata,
        )
        return True

    async def _run_nl_intent(
        self,
        chat_id: int,
        user_id: int,
        intent: str,
        space: str,
        *,
        command: str = "",
        args: str = "",
        is_group: bool = False,
        username: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if intent == "space":
            await self._handle_space(chat_id=chat_id, user_id=user_id, text=f"/space {space}")
            return
        if intent == "intake":
            await self._handle_intake(chat_id=chat_id, user_id=user_id, text=f"/intake {space}")
            return
        if intent == "command":
            await self._execute_nl_registry_command(
                chat_id=chat_id,
                user_id=user_id,
                command=command,
                args=args,
                text="",
                is_group=is_group,
                username=username,
                metadata=metadata,
            )

    async def _handle_pending_api_key_input(self, chat_id: int, user_id: int, text: str) -> bool:
        """Handle a pending API key reply prompted by the prov_cfg_ callback.

        Returns True if the message was consumed (key stored, cancelled, or
        invalid — any case where normal dispatch should be suppressed).
        """
        pending_map: dict = getattr(self, "_pending_api_key_input", {})
        entry = pending_map.get(user_id)
        if not entry:
            return False
        # Skip slash commands so /cancel, /provider etc. still work normally
        if text.strip().startswith("/"):
            return False

        lowered = text.strip().lower()
        prompt_msg_id = entry.get("prompt_msg_id")

        async def _delete_prompt() -> None:
            if prompt_msg_id:
                try:
                    await self._api_call(
                        "deleteMessage",
                        {"chat_id": chat_id, "message_id": prompt_msg_id},
                    )
                except Exception:  # noqa: BLE001
                    pass

        if lowered in {"cancel", "stop", "abort", "no"}:
            pending_map.pop(user_id, None)
            await _delete_prompt()
            await self.send_message(chat_id, _tr("tg.cmd.apikey_cancelled"), parse_mode=None)
            return True

        api_key = text.strip()
        if len(api_key) < 10:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.apikey_invalid"),
                parse_mode=None,
            )
            return True

        provider_id = entry.get("provider", "")
        pending_map.pop(user_id, None)
        await _delete_prompt()

        # Store key in vault
        try:
            from navig.vault import get_vault

            get_vault().add(
                provider_id,
                "api_key",
                {"api_key": api_key},
                profile_id="default",
                label=f"{provider_id.title()} Key",
            )
            logger.info("API key for %s stored in vault via Telegram", provider_id)
        except Exception as exc:
            logger.warning("Failed to store API key for %s in vault: %s", provider_id, exc)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.apikey_save_failed", error=exc),
                parse_mode=None,
            )
            return True

        # Trigger provider activation with the newly saved key
        try:
            from navig.providers.registry import get_provider

            manifest = get_provider(provider_id)
            cb_handler = getattr(self, "_cb_handler", None)
            if manifest and cb_handler is not None:
                await cb_handler._activate_provider_with_defaults(
                    "", chat_id, 0, provider_id, manifest
                )
            else:
                self._update_llm_mode_router(provider_id, {"small": "", "big": "", "coder_big": ""})
                prov_name_disp = manifest.display_name if manifest else provider_id
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.apikey_saved_for", provider=html.escape(prov_name_disp)),
                    parse_mode="HTML",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Post-key-entry activation failed for %s: %s", provider_id, exc)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.apikey_saved", provider=provider_id),
                parse_mode="HTML",
            )

        return True

    async def _handle_pending_journal_input(
        self,
        chat_id: int,
        text: str,
        reply_to_message_id: int | None,
        dictated: bool = False,
    ) -> bool:
        """Capture the entry owed to the journal after the day was closed.

        ``dictated`` marks a reply that arrived as a voice note — by then *text*
        is already the transcript, because the voice pipeline transcribes and
        falls through to this chain.

        Consumed ONLY when the message is a reply to the prompt the closing card
        sent. That is deliberately strict: the alternative — treating any message
        from a chat with an open prompt as the entry — would silently swallow an
        ordinary question into a file instead of answering it, and the owner would
        have no way to tell which happened.

        Returns True when the message was consumed.
        """
        if not text or not reply_to_message_id:
            return False

        from navig.spaces import habit_tracker

        day, prompt_id = habit_tracker.journal_prompt(chat_id)
        if not day or not prompt_id or reply_to_message_id != prompt_id:
            return False

        if text.strip().lower() in {"skip", "cancel", "stop", "no", "-"}:
            habit_tracker.clear_journal_prompt(chat_id)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.journal_skipped", day=day),
                parse_mode=None,
            )
            return True

        from navig.spaces import journal

        tracker = habit_tracker.resolve_target(chat_id)
        try:
            path, written = journal.append_entry(tracker, day, text, dictated=dictated)
        except OSError as exc:
            logger.warning("journal write failed (chat=%s): %s", chat_id, exc)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.journal_write_failed"),
                parse_mode=None,
            )
            return True

        habit_tracker.clear_journal_prompt(chat_id)
        # The confirmation names the file. "Saved" alone is unverifiable, and this
        # is a system whose whole point is that the record exists on disk.
        await self.send_message(
            chat_id,
            _tr(
                "tg.cmd.journal_written" if written else "tg.cmd.journal_already",
                name=path.name,
            ),
            parse_mode=None,
        )
        # The entry itself is filed in NAVIG OS too: the journal is readable there,
        # with or without this chat.
        await _feed_reply("journal_saved", f"📓 {day or path.stem}", text)

        # Reading the entry back — strictly AFTER the write is confirmed, and
        # strictly best-effort. The entry is the thing that must never be lost;
        # a reflection is a bonus on top of it, so nothing here may raise into a
        # path that has already told the operator their day was recorded.
        #
        # ⚠ The CALL is guarded, not just the method body. The first version
        # guarded only the body, which left the attribute lookup itself
        # unprotected — and that is not hypothetical: every test double that
        # drives this handler is a plain object, so `self._maybe_reflect_on_journal`
        # raised AttributeError one line after "✅ … The day is recorded."
        # A promise that the entry survives has to cover reaching the code that
        # makes it, not only running it.
        try:
            await self._maybe_reflect_on_journal(chat_id, text, day=day, tracker=tracker)
        except Exception as exc:  # noqa: BLE001
            logger.warning("journal reflection skipped (chat=%s): %s", chat_id, exc)
        return True

    async def _maybe_reflect_on_journal(
        self, chat_id: int, entry: str, *, day: str | None = None, tracker=None
    ) -> None:
        """Send a reflective read-back of *entry*, if the operator asked for one.

        ⚠ OPT-IN, and deliberately so. This hands a private journal to a model;
        that is a choice someone makes, not one they discover after the fact.
        `journal.reflect` defaults to OFF and the prompt says nothing about it
        until it is on. Enable with:

            navig config set journal.reflect true

        Read through `coerce_bool` because `navig config set … false` stores the
        STRING "false", which is truthy — the documented-toggle footgun this repo
        gates on (`test_config_booleans_are_coerced.py`).
        """
        from navig.spaces import journal_reflection  # noqa: PLC0415

        # The toggle is read in ONE place (still through `coerce_bool`), so the
        # CLI's `navig habit review` and this hook cannot disagree about it.
        if not journal_reflection.is_enabled():
            return

        # Below roughly a sentence there is nothing to read back, and saying
        # something anyway is how a reflection becomes noise. That gates the DAY's
        # read-back only: the week is judged on its own entries, so a short or
        # failed Sunday entry must not skip it — nothing in this block returns.
        if len((entry or "").strip()) >= 40:
            try:
                from navig.telegram import ai_actions  # noqa: PLC0415
                from navig.telegram.habit_actions import _t  # noqa: PLC0415

                res = await ai_actions.run_text_action(
                    "reflect",
                    entry,
                    is_owner=True,
                    max_chars=journal_reflection.DAY_MAX_CHARS,
                    mode=journal_reflection.DEFAULT_MODE,
                    model_override=journal_reflection.model_override(),
                )
                body = (res.get("result") or "").strip() if res.get("ok") else ""
                if not body:
                    # Say so rather than going quiet: silence here is
                    # indistinguishable from "the feature is off", and the operator
                    # turned it on.
                    logger.info("journal reflection unavailable: %s", res.get("reason") or "empty")
                    await self.send_message(
                        chat_id, _t("habit.journal.reflect.failed"), parse_mode=None
                    )
                else:
                    heading = _t("habit.journal.reflect.heading")
                    await self.send_message(chat_id, f"{heading}\n\n{body}", parse_mode=None)
                    await _feed_reply("journal_reflection", heading, body)
            except Exception as exc:  # noqa: BLE001
                logger.warning("journal reflection failed (chat=%s): %s", chat_id, exc)

        # The week, on the day it closes — AFTER the day's own read-back and in
        # its own guard, so a failure here can cost neither the entry nor the
        # daily reflection already sent. Sunday is the trigger because the card
        # asks for the day in the evening, so the week's read-back naturally
        # follows Sunday's entry rather than needing a schedule of its own.
        if not (day and tracker is not None and journal_reflection.closes_a_week(day)):
            return
        try:
            from datetime import date as _date  # noqa: PLC0415

            from navig.telegram.habit_actions import _t  # noqa: PLC0415

            week_body = await journal_reflection.week(tracker, _date.fromisoformat(day))
            if not week_body:
                # Fewer than two entries this week, or the model declined:
                # nothing to say is said with silence here, because the daily
                # read-backs already show the feature is on.
                return
            week_heading = _t("habit.journal.reflect.week_heading")
            await self.send_message(chat_id, f"{week_heading}\n\n{week_body}", parse_mode=None)
            await _feed_reply("journal_reflection", week_heading, week_body)
        except Exception as exc:  # noqa: BLE001
            logger.warning("weekly journal reflection failed (chat=%s): %s", chat_id, exc)

    async def _handle_eve_pending_reply(self, chat_id: int, user_id: int, text: str) -> bool:
        """Capture user replies to eve:log_shipped and eve:plan_tomorrow prompts.

        Returns True when the reply was consumed (state cleared), False otherwise.
        """
        if not text or text.strip().startswith("/"):
            return False

        from navig.store.runtime import get_runtime_store

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        pending = dict(context.get("eve_pending") or {})
        if not pending.get("active"):
            return False

        entry_type = str(pending.get("type") or "")
        lowered = text.strip().lower()

        from navig.core.i18n import t as _t
        from navig.telegram.briefing_cards import CANCEL_WORDS

        if lowered in CANCEL_WORDS:
            context["eve_pending"] = {"active": False}
            # No `channel` parameter, and `mode` is REQUIRED — this raised TypeError, and
            # unlike the keyboards sites it is not inside a try, so the evening-log reply
            # crashed outright. `persona` is passed because the UPSERT does
            # `persona = excluded.persona`: omitting it would erase the user's persona.
            store.set_ai_state(
                user_id=user_id,
                chat_id=chat_id,
                mode=state.get("mode") or "inactive",  # a pending reply never enables auto mode
                persona=state.get("persona"),  # None keeps the stored persona
                context=context,
            )
            await self.send_message(chat_id, _t("briefing.reply.skipped"), parse_mode=None)
            return True

        # Persist the captured text. A save that did not happen must NOT come back
        # as a checkmark: `_save` used to swallow its own failure, so the reply said
        # "✅ Logged: <what you typed>" for an entry that was never written — and the
        # morning reminder then had nothing to show. It raises now, and this reports it.
        try:
            from navig.agent.proactive.eve_log import save_priority, save_shipped

            # The operator's text goes into an HTML-parsed message: escaped, or a
            # line like "fixed <b> parsing" breaks the reply (Telegram rejects it).
            said = html.escape(text.strip())
            if entry_type == "shipped":
                save_shipped(text.strip())
                confirm = (
                    f"✅ <b>{html.escape(_t('briefing.reply.logged'))}</b> <i>{said}</i>\n\n"
                    f"<i>{html.escape(_t('briefing.reply.logged_tail'))}</i>"
                )
            elif entry_type == "priority":
                save_priority(text.strip())
                confirm = (
                    f"📌 <b>{html.escape(_t('briefing.reply.anchor_set'))}</b> <i>{said}</i>\n\n"
                    f"<i>{html.escape(_t('briefing.reply.anchor_tail'))}</i>"
                )
            else:
                confirm = html.escape(_t("briefing.reply.noted"))
        except Exception as exc:
            logger.warning("eve_pending save failed: %s", exc)
            # Echo the text back: it is the only copy left, and the operator can
            # retype it somewhere that persists rather than lose the day's entry.
            confirm = (
                # User text into an HTML-parsed message — escape it.
                _tr("tg.cmd.evening_save_failed", text=html.escape(text.strip()))
            )
            # The prompt stays armed: clearing it here routed the resent text as an
            # ordinary message, so "send it again" could never log anything.
            await self.send_message(chat_id, confirm, parse_mode="HTML")
            return True

        context["eve_pending"] = {"active": False}
        store.set_ai_state(
            user_id=user_id,
            chat_id=chat_id,
            mode=state.get("mode") or "inactive",  # a pending reply never enables auto mode
            persona=state.get("persona"),  # None keeps the stored persona
            context=context,
        )
        await self.send_message(chat_id, confirm, parse_mode="HTML")
        return True

    async def _handle_nl_pending_reply(self, chat_id: int, user_id: int, text: str) -> bool:
        from navig.store.runtime import get_runtime_store

        if not text or text.strip().startswith("/"):
            return False

        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        pending = dict(context.get("nl_pending") or {})
        if not pending.get("active"):
            return False

        lowered = text.strip().lower()
        # Decision-model judge (shadow-only): these word lists are exact English, so
        # "да", "oui" or "yes please" land in "other". Clef reads the same reply.
        from navig.agent import judges

        judges.confirm_reply(
            text,
            " ".join(
                str(pending.get(k) or "") for k in ("intent", "space", "command", "args")
            ).strip(),
            "cancel"
            if lowered in {"cancel", "stop", "no", "abort"}
            else "confirm"
            if lowered in {"yes", "ok", "go", "proceed", "run"}
            else "other",
        )
        if lowered in {"cancel", "stop", "no", "abort"}:
            context["nl_pending"] = {"active": False}
            self._runtime_state_with_context(user_id, chat_id, context)
            await self.send_message(
                chat_id, _tr("tg.cmd.nl_cancelled"), parse_mode=None
            )
            return True

        if lowered in {"yes", "ok", "go", "proceed", "run"}:
            intent = str(pending.get("intent") or "")
            space = str(pending.get("space") or "")
            command = str(pending.get("command") or "")
            args = str(pending.get("args") or "")
            context["nl_pending"] = {"active": False}
            self._runtime_state_with_context(user_id, chat_id, context)
            await self._run_nl_intent(
                chat_id=chat_id,
                user_id=user_id,
                intent=intent,
                space=space,
                command=command,
                args=args,
            )
            return True

        await self.send_message(
            chat_id,
            _tr("tg.cmd.nl_pending"),
            parse_mode="HTML",
        )
        return True

    async def _execute_nl_pending_after_delay(
        self,
        chat_id: int,
        user_id: int,
        pending_id: str,
        delay_seconds: int = 3,
    ) -> None:
        from navig.store.runtime import get_runtime_store

        await asyncio.sleep(max(0, delay_seconds))
        store = get_runtime_store()
        state = store.get_ai_state(user_id) or {}
        context = dict(state.get("context") or {})
        pending = dict(context.get("nl_pending") or {})
        if not pending.get("active"):
            return
        if str(pending.get("id") or "") != pending_id:
            return

        intent = str(pending.get("intent") or "")
        space = str(pending.get("space") or "")
        command = str(pending.get("command") or "")
        args = str(pending.get("args") or "")
        context["nl_pending"] = {"active": False}
        self._runtime_state_with_context(user_id, chat_id, context)
        await self._run_nl_intent(
            chat_id=chat_id,
            user_id=user_id,
            intent=intent,
            space=space,
            command=command,
            args=args,
        )

    async def _handle_nl_callback(
        self,
        cb_id: str,
        cb_data: str,
        chat_id: int,
        user_id: int,
    ) -> None:
        if cb_data.startswith("nl_pick:"):
            command = cb_data.split(":", 1)[1].strip().lower()
            ack_text = await self._handle_nl_command_pick(chat_id, user_id, command)
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": ack_text,
                    "show_alert": False,
                },
            )
            return

        if cb_data == "nl_yes":
            await self._handle_nl_pending_reply(chat_id, user_id, "yes")
            await self._api_call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": _tr("tg.cmd.btn.running_now"),
                    "show_alert": False,
                },
            )
            return

        await self._handle_nl_pending_reply(chat_id, user_id, "cancel")
        await self._api_call(
            "answerCallbackQuery",
            {
                "callback_query_id": cb_id,
                "text": _tr("tg.cmd.btn.cancelled"),
                "show_alert": False,
            },
        )

    async def _handle_user(self, chat_id: int, user_id: int, username: str) -> None:
        """Show user profile, preferences, and session state (/user)."""
        is_group = chat_id != user_id

        # ── Identity ──────────────────────────────────────────────────────
        header = _tr("tg.cmdx.user.title")
        if username:
            header += f" — @{username}"
        lines: list[str] = [header, ""]
        lines.append(_tr("tg.cmdx.user.user_id", id=user_id))
        if is_group:
            lines.append(_tr("tg.cmdx.user.chat_id", id=chat_id))

        # ── Auth ──────────────────────────────────────────────────────────
        if getattr(self, "allowed_users", None):
            is_allowed = user_id in self.allowed_users
            auth_label = (
                f"{_ni('tick')} " + _tr("tg.cmdx.user.allowed")
                if is_allowed
                else _tr("tg.cmdx.user.not_allowed")
            )
        else:
            auth_label = f"{_ni('tick')} " + _tr("tg.cmdx.user.open_access")
        lines.append(f"{_ni('auth')} " + _tr("tg.cmdx.user.auth", label=auth_label))

        # ── AI settings ───────────────────────────────────────────────────
        lines.append("")
        lines.append(_tr("tg.cmdx.user.ai_settings"))

        # Model tier preference
        if hasattr(self, "_get_user_tier_pref"):
            tier = self._get_user_tier_pref(chat_id, user_id)
        else:
            tier = (getattr(self, "_user_model_prefs", {}) or {}).get(user_id, "")
        lines.append(
            f"{_ni('brain')} " + _tr("tg.cmdx.user.model_tier", tier=tier or "auto")
        )

        # Active provider from LLM router
        active_prov = ""
        try:
            from navig.llm.router import get_llm_router

            lr = get_llm_router()
            if lr:
                _m = lr.modes.get_mode("big_tasks")
                if _m and getattr(_m, "provider", None):
                    active_prov = _m.provider
        except Exception:  # noqa: BLE001
            pass
        lines.append(
            _tr(
                "tg.cmdx.user.provider",
                provider=active_prov or _tr("tg.cmdx.user.not_set"),
            )
        )

        # ── Preferences (from session metadata) ───────────────────────────
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                session = sm.get_or_create_session(chat_id, user_id, is_group=is_group)
                voice_on = sm.get_session_metadata(
                    chat_id, user_id, "voice_replies_enabled", False, is_group=is_group
                )
                mode = sm.get_session_metadata(
                    chat_id, user_id, "agent_mode", "", is_group=is_group
                ) or sm.get_session_metadata(chat_id, user_id, "focus_mode", "", is_group=is_group)
                from navig.gateway.channels.focus_modes import DEFAULT_MODE

                mode = mode if mode in ("standard", "creative") else DEFAULT_MODE
                msg_count = getattr(session, "message_count", 0)
                lines.append("")
                lines.append(_tr("tg.cmdx.user.preferences"))
                lines.append(
                    f"{_ni('voice')} "
                    + _tr(
                        "tg.cmdx.user.voice_replies",
                        state=_tr("tg.cmdx.user.on") if voice_on else _tr("tg.cmdx.user.off"),
                    )
                )
                lines.append(f"{_ni('focus')} " + _tr("tg.cmdx.user.agent_mode", mode=mode))
                if msg_count:
                    lines.append(f"{_ni('note')} " + _tr("tg.cmdx.user.msgs", n=msg_count))
            except Exception as _e:  # noqa: BLE001
                logger.debug("_handle_user session fetch failed: %s", _e)

        # Debug mode flag
        if getattr(self, "_debug_users", None) and user_id in self._debug_users:
            lines.append(f"{_ni('debug')} " + _tr("tg.cmdx.user.debug_on"))

        # ── Inline keyboard ───────────────────────────────────────────────
        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.settings"), "callback_data": "st_goto_settings"},
                {"text": _tr("tg.cmd.btn.voice"), "callback_data": "st_goto_voice"},
                {"text": _tr("tg.cmd.btn.focus"), "callback_data": "st_goto_focus"},
            ],
            [
                {"text": _tr("tg.cmd.btn.provider"), "callback_data": "st_goto_providers"},
                {"text": _tr("tg.cmd.btn.models"), "callback_data": "st_goto_model"},
                {"text": _tr("tg.cmd.btn.status"), "callback_data": "helpme"},
            ],
            [{"text": _tr("tg.cmd.btn.close"), "callback_data": "prov_close"}],
        ]
        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML", keyboard=keyboard)

    async def _handle_mode(self, chat_id: int, text: str = "", user_id: int = 0) -> None:
        """Set the agent mode — the LIVE ``chat_mode`` preference (``standard`` |
        ``creative``) the agent runtime shows and Creative-side gates read.

        Retired focus-mode requests (work / deep-focus / … / the old tone creative)
        behave as Standard and get a short "retired" notice — the obsolete choices
        are never re-offered. DND is NOT gated by mode anymore (``dnd_enabled``).
        Vocabulary comes from the single source of truth
        (``navig.gateway.channels.focus_modes``), keyed on ``_VALID_MODES``.
        """
        from navig.gateway.channels.focus_modes import (
            AGENT_MODES,
            DEFAULT_MODE,
            resolve,
        )

        mode_arg = command_args(text)
        _uid = user_id or chat_id
        _is_grp = chat_id != _uid

        def _current() -> str:
            try:
                from navig.agent.proactive.user_state import get_user_state_tracker

                return get_user_state_tracker().get_preference("chat_mode", DEFAULT_MODE)
            except Exception:  # noqa: BLE001
                return DEFAULT_MODE

        if not mode_arg or mode_arg.lower() in ("help", "list"):
            current = _current()
            lines = [_tr("tg.cmdx.mode.title") + "\n"]
            for mid, fm in AGENT_MODES.items():
                active_marker = " " + _tr("tg.cmdx.mode.active") if mid == current else ""
                lines.append(
                    f"{fm.emoji} <code>{mid}</code>{active_marker}\n<i>{fm.description}</i>"
                )
            lines.append("\n" + _tr("tg.cmdx.mode.footer"))
            await self.send_message(chat_id, "\n\n".join(lines), parse_mode="HTML")
            return

        canonical, was_legacy = resolve(mode_arg)
        if canonical is None:
            available = "  ".join(f"<code>{k}</code>" for k in AGENT_MODES)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.unknown_mode", mode=html.escape(mode_arg), available=available),
                parse_mode="HTML",
            )
            return

        fm = AGENT_MODES[canonical]
        # agent_mode (session, drives the settings keyboard chip) — chat_mode
        # (user-state) drives agent behaviour; both get the SAME canonical id.
        # The old `focus_mode` metadata key is no longer written; readers fall back to it.
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                sm.set_session_metadata(chat_id, _uid, "agent_mode", canonical, is_group=_is_grp)
            except Exception as e:
                logger.debug("Failed to persist agent_mode: %s", e)
        try:
            from navig.agent.proactive.user_state import get_user_state_tracker

            get_user_state_tracker().set_preference("chat_mode", canonical)
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        if was_legacy:
            await self.send_message(
                chat_id,
                _tr(
                    "tg.cmd.mode_retired",
                    mode=html.escape(mode_arg),
                    confirmation=fm.confirmation,
                ),
                parse_mode="HTML",
            )
            return
        await self.send_message(chat_id, fm.confirmation, parse_mode=None)

    async def _handle_testing(self, chat_id: int, user_id: int = 0, text: str = "") -> None:
        """``/testing`` — open the campaign control centre as one live card.

        The screens belong to the navig-distribution plugin (``testing_center``): core
        owns only this entry point, so a profile without the plugin gets one honest line
        instead of an import traceback, and every press lands in the same card framework
        every other NAVIG card uses (authorisation included).
        """
        try:
            from navig_distribution import testing_center  # type: ignore[import]

            from navig.telegram.cards import Context, send_card
        except ImportError:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.testing_centre"),
                parse_mode=None,
            )
            return
        await send_card(chat_id, testing_center.overview_screen(),
                        Context(testing_center.PREFIX, "root"), channel=self)

    async def _handle_deleted(
        self,
        chat_id: int,
        text: str = "",
        is_group: bool = False,
    ) -> None:
        """``/deleted [count]`` — the recent deletions as the same formatted card the
        alert's "Full list" button sends (one path: ``user_deletions.send_list``).

        It used to relay the CLI's Rich table, which a phone wraps into noise and
        which showed raw UTC. Private chats only: the list quotes the operator's
        deleted messages, and a group is not the place to read them back."""
        if is_group:
            await self.send_message(
                chat_id, _tr("tg.cmd.deleted_private"), parse_mode=None)
            return
        from navig.telegram import user_deletions as ud  # noqa: PLC0415

        parts = (text or "").split()
        limit = ud.LIST_LIMIT
        if len(parts) > 1 and parts[1].isdigit():
            limit = max(1, min(int(parts[1]), ud.LIST_LIMIT))
        try:
            from navig.telegram import accounts  # noqa: PLC0415

            store = accounts.catalog(accounts.resolve("default"))
            rows = ud.deleted_rows(store, limit=limit)
        except Exception:  # noqa: BLE001 — answer the operator, never the model
            logger.warning("/deleted: catalog read failed", exc_info=True)
            await self.send_message(chat_id, _tr("tg.cmd.deletions_read_failed"), parse_mode=None)
            return
        if not await ud.send_list(self, chat_id, rows):
            await self.send_message(chat_id, _tr("tg.cmd.list_send_failed"), parse_mode=None)

    async def _handle_lang(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
    ) -> None:
        """Set the global output language — ``user.language`` — from chat.

        Exists because the model was already answering ``/lang Russian`` with a
        cheerful "Язык переключён на русский" and writing **nothing**: an
        unregistered slash command falls through to the agent, which has no way
        to change configuration but every incentive to sound like it did. A
        confirmation the operator cannot distinguish from a real one is worse
        than an error, so this command performs the write and reports the value
        it read back.
        """
        from navig.core.language import CFG_LANGUAGE, normalise_language

        raw = (text or "").strip()
        # Strip the command token itself (`/lang`, `/lang@botname`).
        arg = raw.split(" ", 1)[1].strip() if " " in raw else ""

        if not arg:
            try:
                from navig.config import ConfigManager

                current = normalise_language(ConfigManager().get(CFG_LANGUAGE, ""))
            except Exception as exc:  # noqa: BLE001
                logger.debug("/lang read failed: %s", exc)
                current = None
            from navig.telegram import card_transport, lang_card  # noqa: PLC0415

            card = lang_card.picker_card(current=str(current or ""))
            await card_transport.send_card(self, chat_id, card)
            return

        value = normalise_language(arg)
        try:
            from navig.config import ConfigManager

            cm = ConfigManager()
            cm.set_global(CFG_LANGUAGE, value or "auto")
            # Read back rather than echoing what we were handed: a write that
            # silently failed must not produce a success message.
            saved = normalise_language(ConfigManager().get(CFG_LANGUAGE, ""))
        except Exception as exc:  # noqa: BLE001
            logger.warning("/lang could not save the language: %s", exc)
            # Name the cause only when it IS the cause: a validation or
            # serialisation failure is not an unwritable config.
            reason_text = (
                _tr("tg.cmd.language_save_failed")
                if isinstance(exc, OSError)
                else _tr("tg.cmd.language_save_failed_other", error=type(exc).__name__)
            )
            await self.send_message(
                chat_id,
                reason_text,
                parse_mode=None,
            )
            return

        from navig.telegram import card_transport, lang_card  # noqa: PLC0415

        if (saved or None) != (value or None):
            # The write did not land: say that, with both values, instead of echoing the
            # request back as success (the failure the command was written to prevent).
            await card_transport.send_card(
                self,
                chat_id,
                lang_card.mismatch_card(requested=str(value or "auto"), saved=str(saved or "")),
            )
            return

        await card_transport.send_card(
            self,
            chat_id,
            lang_card.saved_card(requested=str(value or "auto"), saved=str(saved or "")),
        )

    async def _handle_tier_override(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
    ) -> None:
        """Handle /big /small /coder /auto from dynamic slash dispatch."""
        token = (text or "").strip().split(" ", 1)[0].lower()
        cmd = token.split("@", 1)[0]
        if cmd not in {"/big", "/small", "/coder", "/auto"}:
            await self.send_message(
                chat_id,
                _tr("tg.cmdx.tier.use"),
                parse_mode="HTML",
            )
            return
        if not hasattr(self, "_handle_tier_command"):
            await self.send_message(
                chat_id,
                _tr("tg.cmd.tier_handler_missing"),
                parse_mode=None,
            )
            return
        await self._handle_tier_command(chat_id, user_id, cmd)

    async def _handle_voiceon_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        is_group: bool = False,
    ) -> None:
        """Enable voice replies from dynamic slash dispatch."""
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                sm.set_session_metadata(
                    chat_id, user_id, "voice_replies_enabled", True, is_group=is_group
                )
            except Exception as _e:  # noqa: BLE001
                logger.debug("_handle_voiceon_cmd session update failed: %s", _e)
        await self.send_message(chat_id, _tr("tg.cmd.voice_on"), parse_mode=None)

    async def _handle_incognito_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        is_group: bool = False,
        text: str = "",
    ) -> None:
        """Toggle incognito for this chat: ``/incognito``, ``/incognito on|off``."""
        if not _HAS_SESSIONS:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.incognito_unavailable"),
                parse_mode=None,
            )
            return
        parts = (text or "").split()
        arg = parts[1].lower() if len(parts) > 1 else ""
        try:
            sm = get_session_manager()
            current = bool(
                sm.get_session_metadata(chat_id, user_id, "incognito", False, is_group=is_group)
            )
            if arg in ("on", "off"):
                on = arg == "on"
            elif arg in ("", "toggle"):
                on = not current
            else:
                await self.send_message(
                    chat_id, _tr("tg.cmdx.incognito.usage"), parse_mode=None
                )
                return
            # None clears the key, so an off chat carries no flag at all.
            sm.set_session_metadata(
                chat_id, user_id, "incognito", True if on else None, is_group=is_group
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("incognito toggle failed: %s", exc)
            await self.send_message(
                chat_id, _tr("tg.cmd.incognito_failed"), parse_mode=None
            )
            return
        if on:
            msg = (
                _tr("tg.cmd.incognito_on")
            )
        else:
            msg = _tr("tg.cmd.incognito_off")
        await self.send_message(chat_id, msg, parse_mode=None)

    async def _handle_voiceoff_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        is_group: bool = False,
    ) -> None:
        """Disable voice replies from dynamic slash dispatch."""
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                sm.set_session_metadata(
                    chat_id, user_id, "voice_replies_enabled", False, is_group=is_group
                )
            except Exception as _e:  # noqa: BLE001
                logger.debug("_handle_voiceoff_cmd session update failed: %s", _e)
        await self.send_message(
            chat_id,
            _tr("tg.cmd.voice_off"),
            parse_mode=None,
        )

    async def _handle_autoheal(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
    ) -> None:
        """Delegate /autoheal to AutoHealMixin (TelegramChannel is a flat class)."""
        try:
            from navig.gateway.channels.telegram_autoheal import AutoHealMixin

            await AutoHealMixin._handle_autoheal(self, chat_id, user_id, text)
        except Exception as _e:  # noqa: BLE001
            logger.debug("_handle_autoheal delegation failed: %s", _e)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.autoheal_unavailable"),
                parse_mode=None,
            )

    async def _handle_trace_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
    ) -> None:
        """Handle /trace + /trace debug on|off from dynamic slash dispatch."""
        trace_arg = text.strip()[len("/trace") :].strip().lower() if text else ""
        if trace_arg in ("debug on", "debug"):
            self._set_debug_mode(user_id, True)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.debug_on"),
                parse_mode="HTML",
            )
            return
        if trace_arg == "debug off":
            self._set_debug_mode(user_id, False)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.debug_off"),
                parse_mode="HTML",
            )
            return
        await self._handle_trace(chat_id, user_id)

    async def _handle_restart_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        metadata: dict | None = None,
    ) -> None:
        """Delegate /restart from dynamic slash dispatch to TelegramChannel implementation."""
        restart_arg = text.strip()[len("/restart") :].strip() if text else ""
        if not restart_arg:
            restart_arg = "daemon"
        if hasattr(self, "_handle_restart"):
            await self._handle_restart(chat_id, user_id, metadata or {}, restart_arg)
            return
        await self.send_message(chat_id, _tr("tg.cmd.restart_unavailable"), parse_mode=None)

    async def _handle_doctor_cmd(self, chat_id: int, user_id: int = 0, text: str = "") -> None:
        """/doctor - the engine's health check, with Heal / Re-check / Restart buttons."""
        from navig.telegram import engine_actions

        await engine_actions.send_doctor(self, chat_id)

    async def _handle_os_cmd(self, chat_id: int, user_id: int = 0, text: str = "") -> None:
        """/os - whether NAVIG OS is running on this computer, and its paired devices."""
        from navig.telegram import engine_actions

        await engine_actions.send_os(self, chat_id)

    async def _handle_skill_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        metadata: dict | None = None,
    ) -> None:
        """Delegate /skill from dynamic slash dispatch to TelegramChannel implementation."""
        skill_arg = command_args(text) if text else ""
        if hasattr(self, "_handle_skill"):
            await self._handle_skill(chat_id, user_id, skill_arg, metadata or {})
            return
        await self.send_message(chat_id, _tr("tg.cmd.skill_unavailable"), parse_mode=None)

    # -- Model routing UI ------------------------------------------------------

    async def _probe_bridge_grid(self) -> tuple[bool, str]:
        """Return ``(is_online, display_url)``.  Reads bridge-registry.json first."""
        import socket as _sock
        from pathlib import Path as _P

        try:
            reg_path = _P.home() / ".navig" / "bridge-registry.json"
            if reg_path.exists():
                data = json.loads(reg_path.read_text(encoding="utf-8"))
                entry = data.get("bridge_copilot") or {}
                url = entry.get("url", "")
                if url:
                    import asyncio
                    from urllib.parse import urlparse

                    parsed = urlparse(url)
                    host = parsed.hostname or "127.0.0.1"
                    port = parsed.port or 11435
                    try:
                        reader, writer = await asyncio.wait_for(
                            asyncio.open_connection(host, port), timeout=1.5
                        )
                        writer.close()
                        await writer.wait_closed()
                        return True, f"{host}:{port}"
                    except (asyncio.TimeoutError, ConnectionRefusedError, OSError):
                        return False, f"{host}:{port}"
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        try:
            from navig.providers.bridge_grid_reader import (
                BRIDGE_DEFAULT_PORT,
                get_llm_port,
            )

            port = get_llm_port() or BRIDGE_DEFAULT_PORT
            s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
            s.settimeout(0.5)
            ok = s.connect_ex(("127.0.0.1", port)) == 0
            s.close()
            return ok, f"127.0.0.1:{port}"
        except Exception:
            return False, _tr("tg.cmdx.mem.swap_not_configured")

    async def _handle_models_command(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Interactive model configuration (/models).

        Auto-detects active provider → shows tier summary.
        If no provider is configured, shows a provider picker first.

        /models big|small|coder|auto  — quick-switch tier then confirm.
        """
        # Quick-switch: /models big  --  /models auto  etc.
        tier_arg = ""
        for prefix in ("/models", "/model", "/routing", "/router"):
            if text.lower().startswith(prefix):
                tier_arg = text[len(prefix) :].strip().lower()
                break
        if tier_arg in ("big", "small", "coder", "auto"):
            await self._handle_tier_command(chat_id, user_id, f"/{tier_arg}")
            return

        # Detect active provider
        active_prov = ""
        try:
            from navig.llm.router import get_llm_router

            lr = get_llm_router()
            if lr:
                m = lr.modes.get_mode("big_tasks")
                if m and getattr(m, "provider", None):
                    active_prov = m.provider
        except Exception:  # noqa: BLE001
            pass  # best-effort

        if active_prov:
            # Provider is active → show tier summary
            await self._show_models_tier_summary(
                chat_id,
                active_prov,
                message_id=message_id,
            )
        else:
            # No provider → show mini provider picker
            await self._show_models_provider_picker(
                chat_id,
                message_id=message_id,
            )

    async def _show_models_provider_picker(
        self,
        chat_id: int,
        message_id: int | None = None,
    ) -> None:
        """Show a compact provider picker when /models has no active provider."""
        lines = [
            _tr("tg.cmdx.models.configure"),
            "",
            _tr("tg.cmdx.models.no_provider"),
            _tr("tg.cmdx.models.choose_provider"),
        ]

        keyboard_rows: list = []
        try:
            from navig.providers.registry import list_enabled_providers
            from navig.providers.verifier import verify_provider

            for manifest in list_enabled_providers():
                if manifest.id == "mcp_bridge":
                    continue
                try:
                    result = verify_provider(manifest)
                    key_detected = bool(getattr(result, "key_detected", False))
                    if manifest.tier == "local" and manifest.local_probe:
                        ready = bool(result.local_probe_ok)
                    elif manifest.requires_key:
                        vault_ok, vault_validated = self._provider_vault_validation_status(manifest)
                        ready = (
                            key_detected or vault_ok
                        )  # consistent with _handle_providers: key exists in vault
                    else:
                        ready = True
                except Exception:
                    ready = False
                if not ready:
                    continue
                keyboard_rows.append(
                    [
                        {
                            "text": f"{manifest.emoji} {manifest.display_name}",
                            "callback_data": f"mdl_prov_{manifest.id}",
                        }
                    ]
                )
        except Exception:  # noqa: BLE001
            lines.append("")
            lines.append(_tr("tg.cmdx.models.providers_failed"))

        if not keyboard_rows:
            lines.append("")
            lines.append(_tr("tg.cmdx.models.none_ready"))

        keyboard_rows.append([{"text": _tr("tg.cmd.btn.providers"), "callback_data": "mdl_chgprov"}])
        keyboard_rows.append([{"text": _tr("tg.cmd.btn.close"), "callback_data": "mdl_close"}])

        text_payload = "\n".join(lines)
        if message_id:
            try:
                await self.edit_message(
                    chat_id,
                    message_id,
                    text_payload,
                    parse_mode="HTML",
                    keyboard=keyboard_rows,
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard_rows)

    async def _show_models_tier_summary(
        self,
        chat_id: int,
        prov_id: str,
        message_id: int | None = None,
    ) -> None:
        """Show per-tier model assignments — tap a tier to change its model."""
        emoji, name = "", prov_id
        try:
            from navig.providers.registry import get_provider as _gp

            manifest = _gp(prov_id)
            if manifest:
                emoji = manifest.emoji
                name = manifest.display_name
        except Exception:  # noqa: BLE001
            pass

        # Get current assignments from LLM Mode Router
        current: dict[str, str] = {"small": "—", "big": "—", "coder_big": "—"}
        try:
            from navig.llm.router import get_llm_router

            lr = get_llm_router()
            if lr:
                # Use class reference: self may be TelegramChannel which does not
                # inherit from TelegramCommandsMixin, so self._TIER_TO_MODES would
                # raise AttributeError and silently leave all tiers as "—".
                for tier, modes in TelegramCommandsMixin._TIER_TO_MODES.items():
                    mc = lr.modes.get_mode(modes[0])
                    if mc and getattr(mc, "model", None):
                        if getattr(mc, "provider", "") == prov_id:
                            model = mc.model
                            current[tier] = model.split("/")[-1].split(":")[-1]
        except Exception:  # noqa: BLE001
            logger.debug("Failed to read LLM mode router for tier summary", exc_info=True)

        lines = [
            _tr("tg.cmdx.models.title", emoji=emoji, name=html.escape(name)),
            "",
            _tr("tg.cmdx.models.line_small", model=current["small"]),
            _tr("tg.cmdx.models.line_big", model=current["big"]),
            _tr("tg.cmdx.models.line_code", model=current["coder_big"]),
            "",
            _tr("tg.cmdx.models.tap_tier"),
        ]

        keyboard = [
            [{"text": _tr("tg.cmd.btn.tier_small", model=current["small"]), "callback_data": f"mdl_tier_{prov_id}_s"}],
            [{"text": _tr("tg.cmd.btn.tier_big", model=current["big"]), "callback_data": f"mdl_tier_{prov_id}_b"}],
            [
                {
                    "text": _tr("tg.cmd.btn.tier_code", model=current["coder_big"]),
                    "callback_data": f"mdl_tier_{prov_id}_c",
                }
            ],
            [{"text": _tr("tg.cmd.btn.change_provider"), "callback_data": "mdl_chgprov"}],
            [{"text": _tr("tg.cmd.btn.close"), "callback_data": "mdl_close"}],
        ]

        text_payload = "\n".join(lines)
        if message_id:
            try:
                await self.edit_message(
                    chat_id,
                    message_id,
                    text_payload,
                    parse_mode="HTML",
                    keyboard=keyboard,
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)

    async def _show_models_model_list(
        self,
        chat_id: int,
        prov_id: str,
        tier_code: str,
        page: int = 0,
        message_id: int | None = None,
    ) -> None:
        """Show paginated model list for a tier with ✅ on currently assigned model."""
        PAGE_SIZE = 8

        tier_map: dict[str, tuple[str, str]] = {
            "s": ("small", _tr("tg.kb.tier_small")),
            "b": ("big", _tr("tg.kb.tier_big")),
            "c": ("coder_big", _tr("tg.kb.tier_code")),
        }
        if tier_code not in tier_map:
            return
        tier, tier_label = tier_map[tier_code]

        emoji, name = "", prov_id
        try:
            from navig.providers.registry import get_provider as _gp

            manifest = _gp(prov_id)
            if manifest:
                emoji = manifest.emoji
                name = manifest.display_name
        except Exception:  # noqa: BLE001
            manifest = None

        # Resolve models
        models: list = []
        resolution_failed = False
        if hasattr(self, "_resolve_provider_models"):
            try:
                models = await self._resolve_provider_models(prov_id, manifest=manifest)
            except Exception:  # noqa: BLE001
                resolution_failed = True
                logger.warning("Model resolution failed for provider model list: %s", prov_id)

        # Safety net: fall back to static registry list if resolution failed
        if not models and manifest and getattr(manifest, "models", None):
            models = list(manifest.models)

        if not models:
            try:
                from navig.telegram import card_transport  # noqa: PLC0415
                from navig.telegram import model_list_card as _mlc
            except Exception:  # noqa: BLE001 — wheel drift: the old text answer still works
                _mlc = None
            if _mlc is not None:
                card = _mlc.empty_card(
                    tier_label=tier_label,
                    provider_emoji=emoji,
                    provider_name=name,
                    provider_id=prov_id,
                    failed=resolution_failed,
                )
                if message_id and await card_transport.edit_card(
                    self, chat_id, message_id, card, keyboard=card.keyboard()
                ):
                    return
                if await card_transport.send_card(self, chat_id, card, keyboard=card.keyboard()):
                    return
            lines = [
                f"📝 <b>{html.escape(tier_label)} — {emoji} {html.escape(name)}</b>",
                "",
                (
                    _tr("tg.cmdx.models.load_failed")
                    if resolution_failed
                    else _tr("tg.cmdx.models.none_available")
                ),
            ]
            keyboard = [
                [{"text": _tr("tg.cmd.btn.back_arrow"), "callback_data": f"mdl_back_tiers_{prov_id}"}],
                [{"text": _tr("tg.cmd.btn.close"), "callback_data": "mdl_close"}],
            ]
            text_payload = "\n".join(lines)
            if message_id:
                try:
                    await self.edit_message(
                        chat_id,
                        message_id,
                        text_payload,
                        parse_mode="HTML",
                        keyboard=keyboard,
                    )
                    return
                except Exception:  # noqa: BLE001
                    pass
            await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)
            return

        # Detect current model for this tier
        current_model = ""
        current_provider_name = ""
        try:
            from navig.llm.router import get_llm_router

            lr = get_llm_router()
            if lr:
                # Use class reference (see _show_models_tier_summary for rationale)
                modes = TelegramCommandsMixin._TIER_TO_MODES.get(tier, [])
                if modes:
                    mc = lr.modes.get_mode(modes[0])
                    if mc and getattr(mc, "provider", "") == prov_id:
                        current_model = getattr(mc, "model", "") or ""
                    elif mc and getattr(mc, "provider", ""):
                        # This tier runs somebody else's model; naming it is the whole
                        # point of showing the list, because a pick here switches it.
                        current_provider_name = getattr(mc, "provider", "") or ""
                        try:
                            from navig.providers.registry import get_provider as _gp2

                            other = _gp2(current_provider_name)
                            if other:
                                current_provider_name = other.display_name
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            logger.debug("Failed to read LLM mode router for model list", exc_info=True)

        total_pages = (len(models) + PAGE_SIZE - 1) // PAGE_SIZE
        page = max(0, min(page, total_pages - 1))

        try:
            from navig.telegram import card_transport  # noqa: PLC0415
            from navig.telegram import model_list_card as _mlc
        except Exception:  # noqa: BLE001 — wheel drift: the old text answer still works
            _mlc = None

        if _mlc is not None:
            card = _mlc.model_list_card(
                tier_label=tier_label,
                provider_emoji=emoji,
                provider_name=name,
                provider_id=prov_id,
                tier_code=tier_code,
                models=[str(m) for m in models],
                page=page,
                page_size=PAGE_SIZE,
                current_model=current_model,
                current_provider_name=current_provider_name,
            )
            if message_id and await card_transport.edit_card(
                self, chat_id, message_id, card, keyboard=card.keyboard()
            ):
                return
            if await card_transport.send_card(self, chat_id, card, keyboard=card.keyboard()):
                return

        start = page * PAGE_SIZE
        page_models = models[start : start + PAGE_SIZE]

        lines = [
            f"📝 <b>{tier_label} — {emoji} {html.escape(name)}</b>",
            "",
            _tr("tg.cmdx.models.page", page=page + 1, total=total_pages, count=len(models)),
            "",
            _tr("tg.cmdx.models.tap_model"),
        ]

        keyboard: list = []
        for i, model in enumerate(page_models):
            idx = start + i
            short = model.split("/")[-1].split(":")[-1]
            is_current = model == current_model
            prefix = "✅ " if is_current else ""
            keyboard.append(
                [
                    {
                        "text": f"{prefix}{short}",
                        "callback_data": f"mdl_sel_{prov_id}_{idx}_{tier_code}_{page}",
                    }
                ]
            )

        # Pagination buttons
        nav_row: list = []
        if page > 0:
            nav_row.append(
                {"text": _tr("tg.cmd.btn.prev"), "callback_data": f"mdl_page_{prov_id}_{tier_code}_{page - 1}"}
            )
        if page < total_pages - 1:
            nav_row.append(
                {"text": _tr("tg.cmd.btn.next"), "callback_data": f"mdl_page_{prov_id}_{tier_code}_{page + 1}"}
            )
        if nav_row:
            keyboard.append(nav_row)

        keyboard.append([{"text": _tr("tg.cmd.btn.back_tiers"), "callback_data": f"mdl_back_tiers_{prov_id}"}])
        keyboard.append([{"text": _tr("tg.cmd.btn.close"), "callback_data": "mdl_close"}])

        text_payload = "\n".join(lines)
        if message_id:
            try:
                await self.edit_message(
                    chat_id,
                    message_id,
                    text_payload,
                    parse_mode="HTML",
                    keyboard=keyboard,
                )
                return
            except Exception:  # noqa: BLE001
                pass
        await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)

    async def _handle_ai_command(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """/ai — Compact tier switcher.

        Shows current tier and lets the user switch (Small/Big/Coder/Auto)
        in one tap.  Provider/model details are in /providers and /models.
        """
        current_tier = ""
        if hasattr(self, "_get_user_tier_pref"):
            current_tier = self._get_user_tier_pref(chat_id, user_id)
        else:
            current_tier = (getattr(self, "_user_model_prefs", {}) or {}).get(user_id, "")

        # Quick model summary from LLM Mode Router
        model_summary = ""
        try:
            from navig.llm.router import get_llm_router

            lr = get_llm_router()
            if lr:
                big = lr.modes.get_mode("big_tasks")
                if big and getattr(big, "model", None):
                    short = (big.model or "").split("/")[-1].split(":")[-1]
                    prov = getattr(big, "provider", "") or ""
                    model_summary = "\n" + _tr("tg.cmdx.ai.active", model=f"{prov}:{short}")
        except Exception:  # noqa: BLE001
            pass

        tier_label = {
            "": "auto",
            "small": "small",
            "big": "big",
            "coder_big": "coder",
            "noai": "no AI",
        }.get(current_tier, current_tier)

        lines = [
            _tr("tg.cmdx.ai.title"),
            "",
            _tr("tg.cmdx.ai.current", tier=tier_label) + model_summary,
            "",
            _tr("tg.cmdx.ai.tap"),
        ]

        # Build tier-picker keyboard (2 buttons per row)
        tier_rows: list = []
        tier_order = [
            ("small", _tr("tg.kb.tier_small")),
            ("big", _tr("tg.kb.tier_big")),
            ("coder_big", _tr("tg.cmdx.ai.btn_coder")),
            ("", _tr("tg.cmdx.ai.btn_auto")),
        ]
        row: list = []
        for tier_key, btn_label in tier_order:
            check = " ✓" if current_tier == tier_key else ""
            row.append(
                {
                    "text": f"{btn_label}{check}",
                    "callback_data": f"aitier_{tier_key or 'auto'}",
                }
            )
            if len(row) == 2:
                tier_rows.append(row)
                row = []
        if row:
            tier_rows.append(row)

        tier_rows.append(
            [
                {"text": _tr("tg.cmd.btn.providers"), "callback_data": "nav:providers"},
                {"text": _tr("tg.cmd.btn.models"), "callback_data": "nav:models"},
            ]
        )
        tier_rows.append(
            [
                {"text": _tr("tg.cmd.btn.close"), "callback_data": "ai_close"},
            ]
        )

        payload = "\n".join(lines)
        if message_id:
            await self.edit_message(
                chat_id,
                message_id,
                payload,
                parse_mode="HTML",
                keyboard=tier_rows,
            )
        else:
            await self.send_message(chat_id, payload, parse_mode="HTML", keyboard=tier_rows)

    async def _handle_providers(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """AI Provider Hub — one-tap activation with inline edit-in-place.

        Tap a provider to immediately activate it with curated model defaults.
        The ✅ indicator shows the currently active provider.
        Includes session override banner, vision status, and action shortcuts.
        """
        # Quick-focus: /providers openai  --  /provider anthropic  etc.
        provider_arg = ""
        for prefix in ("/providers", "/provider"):
            if text.lower().startswith(prefix):
                provider_arg = text[len(prefix) :].strip().lower()
                break
        if provider_arg:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.provider_configure", provider=html.escape(provider_arg)),
                parse_mode="HTML",
            )
            return
        bridge_online, bridge_url = await self._probe_bridge_grid()

        active_prov = ""
        # Primary: read ai.default_provider — this is what UnifiedRouter actually uses
        try:
            from navig.config import get_config_manager

            _cfg = get_config_manager().get_global_config() or {}
            active_prov = (_cfg.get("ai") or {}).get("default_provider", "") or ""
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        # Fallback: legacy llm_router modes (pre-UnifiedRouter path)
        if not active_prov:
            try:
                from navig.llm.router import get_llm_router

                lr = get_llm_router()
                if lr:
                    m = lr.modes.get_mode("big_tasks")
                    if m and getattr(m, "provider", None):
                        active_prov = m.provider
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        if not active_prov and bridge_online:
            active_prov = "bridge_copilot"

        try:
            providers = self._list_enabled_providers()
        except Exception:
            providers = []

        user_pref = ""
        if hasattr(self, "_get_user_tier_pref"):
            user_pref = self._get_user_tier_pref(chat_id, user_id)
        else:
            user_pref = getattr(self, "_user_model_prefs", {}).get(user_id, "")

        # ── Session overrides banner ────────────────────────────────────
        session_overrides: dict = {}
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session_overrides = sm.get_all_session_overrides(chat_id, user_id)
        except Exception:  # noqa: BLE001
            pass

        # ── What the card says ──────────────────────────────────────────
        active_name = ""
        if active_prov and active_prov != "bridge_copilot":
            try:
                _am = self._get_provider_info(active_prov)
                active_name = f"{_am.emoji} {_am.display_name}" if _am else active_prov
            except Exception:  # noqa: BLE001
                active_name = active_prov
        elif active_prov == "bridge_copilot":
            active_name = f"{_ni('bolt')} Bridge"

        session_parts: list[str] = []
        _tier_prov_keys = [
            k for k in session_overrides if k.startswith("tier_") and k.endswith("_provider")
        ]
        if _tier_prov_keys:
            session_parts.append(
                "tiers="
                + ",".join(k.replace("tier_", "").replace("_provider", "") for k in _tier_prov_keys)
            )
        if "vision_provider" in session_overrides:
            session_parts.append(f"vision={session_overrides['vision_provider']}")

        bridge_active = active_prov == "bridge_copilot"

        # Compact model routing summary — three rows of the sheet, not a code soup
        routes: list[dict[str, str]] = []
        try:
            from navig.llm.router import get_llm_router

            llm_router = get_llm_router()
            if llm_router:
                for route_label, mode_key in (
                    (_tr("tg.cmdx.route.small_talk"), "small_talk"),
                    (_tr("tg.cmdx.route.big_tasks"), "big_tasks"),
                    (_tr("tg.cmdx.route.coding"), "coding"),
                ):
                    mode = llm_router.modes.get_mode(mode_key)
                    routes.append(
                        {"label": route_label, "model": str(getattr(mode, "model", "") or "")}
                    )
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        # Vision status
        vision: dict[str, str] | None = None
        try:
            from navig.providers.discovery import resolve_vision_model

            vision_result = resolve_vision_model(session_overrides or None)
            if vision_result:
                v_prov, v_model, v_reason = vision_result
                vision = {"model": v_model, "reason": v_reason}
        except Exception:  # noqa: BLE001
            pass


        # ── Provider rows: state is a fact, the button is the one action ─────
        # Bridge is always listed regardless of probe result so users can see it
        # exists even when VS Code is closed; the state column carries the truth.
        providers_view: list[dict[str, str]] = []
        bridge_entry = {
            "id": "bridge",
            "emoji": _ni("bolt"),
            "name": "Bridge",
            "state": "active" if bridge_active else ("ready" if bridge_online else "offline"),
            "data": "prov_bridge" if (bridge_online or bridge_active) else "prov_bridge_offline",
        }
        bridge_inserted = False
        ready_provider_count = 0

        for manifest in providers:
            if manifest.id == "mcp_bridge":
                continue
            vault_has_key = False
            key_detected = False
            result = None
            try:
                result = self._verify_provider(manifest)
                key_detected = bool(getattr(result, "key_detected", False))
                if manifest.tier == "local" and manifest.local_probe:
                    ready = bool(result.local_probe_ok)
                elif manifest.tier == "cloud" and manifest.requires_key:
                    try:
                        vault_has_key, vault_validated = self._provider_vault_validation_status(
                            manifest
                        )
                    except Exception:  # noqa: BLE001
                        vault_has_key = False
                    ready = key_detected or vault_has_key
                elif manifest.requires_key:
                    ready = key_detected
                else:
                    ready = True
            except Exception:
                ready = False

            if not ready:
                state = "ready"
                if (
                    getattr(manifest, "tier", "") == "cloud"
                    and getattr(manifest, "requires_key", False)
                    and not vault_has_key
                ):
                    # 🔒 = locked / needs API key setup (🔑 looks like "has a key")
                    state = "locked"
                elif getattr(manifest, "tier", "") == "local":
                    # Offline local providers stay listed so users know they exist.
                    state = "offline"
                if state != "ready":
                    providers_view.append(
                        {
                            "id": str(manifest.id),
                            "emoji": str(manifest.emoji),
                            "name": str(manifest.display_name),
                            "state": state,
                        }
                    )
                    # Place Bridge after Ollama even when Ollama is offline
                    if manifest.id == "ollama" and not bridge_inserted:
                        providers_view.append(bridge_entry)
                        bridge_inserted = True
                continue

            ready_provider_count += 1
            providers_view.append(
                {
                    "id": str(manifest.id),
                    "emoji": str(manifest.emoji),
                    "name": str(manifest.display_name),
                    "state": "active" if manifest.id == active_prov else "ready",
                }
            )

            # Place Bridge right after Ollama (online path)
            if manifest.id == "ollama" and not bridge_inserted:
                providers_view.append(bridge_entry)
                bridge_inserted = True

        # Fallback: Bridge wasn't placed after Ollama (Ollama absent from registry)
        if not bridge_inserted:
            providers_view.append(bridge_entry)

        from navig.telegram import card_transport, providers_card

        card = providers_card.provider_hub_card(
            providers=providers_view,
            routes=routes,
            active_name=active_name,
            session_parts=session_parts,
            vision=vision,
            noai=(user_pref == "noai"),
            note=(
                ""
                if ready_provider_count
                else _tr("tg.cmdx.prov.none_vault")
            ),
            message_id=message_id,
        )
        keyboard_rows = card.keyboard()

        if message_id:
            if await card_transport.edit_card(self, chat_id, message_id, card, keyboard=keyboard_rows):
                return

        rich_send = getattr(self, "send_rich_message", None)
        if rich_send is not None:
            try:
                sent = await rich_send(
                    chat_id,
                    html=card.rich_html(),
                    fallback_html=card.classic_html(),
                    keyboard=keyboard_rows,
                )
                # ``send_rich_message`` answers None when it could not send at all
                # (no bot session, or rich messages unavailable and no fallback body).
                # Returning there dropped the hub silently; only a delivered dict counts.
                if sent is not None:
                    return
            except Exception:  # noqa: BLE001
                pass  # fall through to the classic send

        await self.send_message(
            chat_id, card.classic_html(), parse_mode="HTML", keyboard=keyboard_rows
        )

    async def _show_provider_activation_confirmation(
        self,
        chat_id: int,
        prov_id: str,
        defaults: dict[str, str],
        message_id: int | None = None,
    ) -> None:
        """Show inline confirmation after one-tap provider activation."""
        emoji, name = "", prov_id
        try:
            from navig.providers.registry import get_provider as _gp

            manifest = _gp(prov_id)
            if manifest:
                emoji = manifest.emoji
                name = manifest.display_name
        except Exception:  # noqa: BLE001
            pass  # best-effort

        def _short(m: str) -> str:
            return m.split("/")[-1].split(":")[-1] if m else "—"

        lines = [
            _tr("tg.cmdx.prov.activated", emoji=emoji, name=html.escape(name)),
            "",
            _tr("tg.cmdx.models.line_small", model=_short(defaults.get("small", ""))),
            _tr("tg.cmdx.models.line_big", model=_short(defaults.get("big", ""))),
            _tr("tg.cmdx.models.line_code", model=_short(defaults.get("coder_big", ""))),
            "",
            _tr("tg.cmdx.models.saved_note"),
        ]

        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.customize_models"), "callback_data": f"prov_customize_{prov_id}"},
                {"text": _tr("tg.cmd.btn.providers_arrow"), "callback_data": "prov_back"},
            ],
            [{"text": _tr("tg.cmd.btn.close"), "callback_data": "prov_close"}],
        ]

        text_payload = "\n".join(lines)
        if message_id:
            try:
                await self.edit_message(
                    chat_id,
                    message_id,
                    text_payload,
                    parse_mode="HTML",
                    keyboard=keyboard,
                )
                return
            except Exception:  # noqa: BLE001
                pass  # fall through to send_message
        await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)

    # ── Dependency seams ── override in a subclass to inject test doubles ──────

    def _get_vault(self):
        """Return the active vault instance.  Override in tests via subclass."""
        from navig.vault import get_vault

        return get_vault()

    def _get_provider_info(self, provider_id: str):
        """Return the provider manifest for *provider_id*, or ``None``."""
        try:
            from navig.providers.registry import get_provider

            return get_provider(provider_id)
        except Exception:  # noqa: BLE001
            return None

    def _list_enabled_providers(self) -> list:
        """Return all enabled provider manifests.  Override in tests."""
        from navig.providers.registry import list_enabled_providers

        return list_enabled_providers()

    def _verify_provider(self, manifest):
        """Verify a single provider manifest.  Override in tests."""
        from navig.providers.verifier import verify_provider

        return verify_provider(manifest)

    def _provider_vault_validation_status(self, manifest) -> tuple[bool, bool]:
        """Return ``(has_vault_key, is_validated)`` for a cloud provider manifest."""
        has_vault_key = False
        validated = False

        try:
            vault = self._get_vault()
            if vault is not None:
                # Primary: canonical label (e.g. "openai") via get_api_key
                try:
                    key = vault.get_api_key(manifest.id)
                    if key:
                        has_vault_key = True
                except Exception:  # noqa: BLE001
                    pass

                # Primary fallback: decryption-free presence check for canonical label.
                # vault.store().get() is pure SQL — safe even when CryptoEngine fails in daemon.
                if not has_vault_key:
                    try:
                        _store = vault.store()
                        if _store.get(manifest.id) is not None:
                            has_vault_key = True
                    except Exception:  # noqa: BLE001
                        pass

                # Secondary: manifest-declared vault_keys (e.g. "openai/api-key")
                if not has_vault_key:
                    store = vault.store()
                    for label in getattr(manifest, "vault_keys", []) or []:
                        try:
                            item = store.get(label)
                        except Exception:
                            continue
                        if item is None:
                            continue
                        has_vault_key = True
                        try:
                            metadata = getattr(item, "metadata", {}) if item else {}
                            if (
                                isinstance(metadata, dict)
                                and metadata.get("validation_success") is True
                            ):
                                validated = True
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("Vault metadata check failed for %s: %s", label, exc)
                        break
                # Tertiary: env_var names as vault labels (covers legacy/alternative
                # storage — e.g. GITHUB_TOKEN stored as 'github_token')
                if not has_vault_key:
                    _already_tried = {manifest.id} | set(getattr(manifest, "vault_keys", []) or [])
                    for var in getattr(manifest, "env_vars", []) or []:
                        var_lower = var.lower()
                        if var_lower in _already_tried:
                            continue
                        try:
                            key = vault.get_api_key(var_lower)
                            if key:
                                has_vault_key = True
                                break
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            item = store.get(var_lower)
                            if item is not None:
                                has_vault_key = True
                                break
                        except Exception:  # noqa: BLE001
                            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("Vault provider readiness check failed: %s", exc)

        return has_vault_key, validated

    async def _resolve_provider_models(self, prov_id: str, manifest=None) -> list[str]:
        """Resolve models for provider using live endpoints when available."""
        models: list[str] = []
        if manifest is None:
            try:
                from navig.providers.registry import _INDEX as PROV_INDEX

                manifest = PROV_INDEX.get(prov_id)
            except Exception:
                manifest = None
        if manifest and getattr(manifest, "models", None):
            models = list(manifest.models)

        if prov_id == "ollama":
            try:
                import aiohttp

                async with (
                    aiohttp.ClientSession() as session,
                    session.get("http://127.0.0.1:11434/api/tags", timeout=2) as response,
                ):
                    data = await response.json()
                    live = [m["name"] for m in data.get("models", []) if m.get("name")]
                    if live:
                        models = live
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not fetch live Ollama models: %s", exc)
            if not models:
                models = ["qwen2.5:7b", "qwen2.5:3b", "phi3.5", "llama3.2"]
            return models

        if prov_id == "llamacpp":
            try:
                import aiohttp

                async with (
                    aiohttp.ClientSession() as session,
                    session.get("http://127.0.0.1:8080/v1/models", timeout=2) as response,
                ):
                    data = await response.json()
                    live = [m["id"] for m in data.get("data", []) if m.get("id")]
                    if live:
                        models = live
            except Exception as exc:  # noqa: BLE001
                logger.debug("Could not fetch live llama.cpp models: %s", exc)
            if not models:
                models = ["llama.cpp/default", "llama3.2", "qwen2.5:7b"]
            return models

        try:
            import os

            import aiohttp

            endpoint = ""
            headers = {}

            def _get_key(pid: str) -> str:
                """Resolve API key for provider from env, then vault/config."""
                env_map = {
                    "openrouter": ["OPENROUTER_API_KEY"],
                    "xai": ["XAI_API_KEY", "GROK_KEY"],
                    "nvidia": ["NVIDIA_API_KEY", "NIM_API_KEY"],
                }
                for _env in env_map.get(pid, []):
                    _v = os.environ.get(_env, "")
                    if _v:
                        return _v
                try:
                    from navig.agent.model_router import _resolve_provider_api_key

                    return _resolve_provider_api_key(pid) or ""
                except Exception:  # noqa: BLE001
                    return ""

            if prov_id == "openrouter":
                api_key = _get_key("openrouter")
                if api_key:
                    endpoint = "https://openrouter.ai/api/v1/models"
                    headers = {"Authorization": f"Bearer {api_key}"}
            elif prov_id == "xai":
                api_key = _get_key("xai")
                if api_key:
                    endpoint = "https://api.x.ai/v1/models"
                    headers = {"Authorization": f"Bearer {api_key}"}
            elif prov_id == "nvidia":
                api_key = _get_key("nvidia")
                if api_key:
                    endpoint = "https://integrate.api.nvidia.com/v1/models"
                    headers = {"Authorization": f"Bearer {api_key}"}

            if endpoint:
                async with (
                    aiohttp.ClientSession() as session,
                    session.get(endpoint, headers=headers, timeout=_PROBE_TIMEOUT) as response,
                ):
                    data = await response.json()
                    # Cloud catalogs list ids that cannot chat (NVIDIA: guard,
                    # embed, reward models) — keep them out of the keyboard and
                    # out of the tier-default fallback, which takes models[0].
                    # Retired ids too: NVIDIA still lists models that 404/410.
                    from navig.llm.liveness import is_retired
                    from navig.providers.capabilities import is_chat_model

                    live = [
                        m["id"]
                        for m in data.get("data", [])
                        if m.get("id") and is_chat_model(m["id"]) and not is_retired(m["id"], prov_id)
                    ]
                    if live:
                        models = live
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not fetch live model list for %s: %s", prov_id, exc)

        return models

    @staticmethod
    def _select_curated_tier_defaults(prov_id: str, models: list[str]) -> dict[str, str]:
        """Select curated defaults for small/big/coder_big tiers."""
        if not models:
            return {"small": "", "big": "", "coder_big": ""}

        lowered = [(m, m.lower()) for m in models]

        def _pick(preferred: tuple[str, ...], fallback: str = "") -> str:
            for raw, low in lowered:
                if any(token in low for token in preferred):
                    return raw
            return fallback or models[0]

        def _first_containing(token: str) -> str:
            """The first model whose id contains *token*, else "" — for a real
            preference, which `_pick`'s any-token match cannot express."""
            return next((raw for raw, low in lowered if token in low), "")

        if prov_id == "openai":
            big = _pick(("gpt-4o",), models[0])
            # prefer mini for small, but not the big gpt-4o itself
            small = _pick(("gpt-4o-mini", "gpt-3.5"), big)
            coder = big
            return {"small": small, "big": big, "coder_big": coder}

        if prov_id == "anthropic":
            big = _pick(("sonnet",), models[0])
            small = _pick(("haiku",), models[-1])
            coder = big
            return {"small": small, "big": big, "coder_big": coder}

        if prov_id == "google":
            big = _pick(("pro",), models[0])
            small = _pick(("flash",), models[-1])
            coder = small  # flash is faster for code
            return {"small": small, "big": big, "coder_big": coder}

        if prov_id == "groq":
            # The old tokens ("70b", "mixtral", "8x7b") named groq's catalog as it
            # was — every one of those ids was decommissioned by 2026-09-26, and
            # "7b" then matched "qwen3.8-27b" as the SMALL tier by accident.
            big = _pick(("120b", "70b"), models[0])
            small = _first_containing("gpt-oss-20b") or _pick(("8b", "7b"), models[-1])
            coder = big
            return {"small": small, "big": big, "coder_big": coder}

        if prov_id == "nvidia":
            # Vision/multimodal models cannot handle plain text chat — exclude them
            # from the text-chat slots to prevent empty responses and fallback to
            # the reasoning model (dracarys) which leaks <think> chains to users.
            _VISION_TOKENS = ("fuyu", "clip", "llava", "blip", "visual", "flamingo", "neva")

            def _pick_text(preferred: tuple[str, ...], fallback: str = "") -> str:
                """Like _pick but excludes vision/multimodal models."""
                text_models = [
                    (r, lw) for r, lw in lowered if not any(vt in lw for vt in _VISION_TOKENS)
                ]
                for raw, low in text_models:
                    if any(token in low for token in preferred):
                        return raw
                # Fallback: first non-vision model, or fallback arg, or first model overall
                return text_models[0][0] if text_models else (fallback or models[0])

            # Prefer largest general model: Qwen3-235B > Llama 405B > 70B
            big = _pick_text(("235b", "405b", "70b", "72b"), models[0])
            # Prefer fast small model: Llama 8B or any 7B, Qwen3-30B as medium option
            # gpt-oss-20b when present: measured 2026-09-26 at 0.6–1.2 s per call,
            # while the "30b" match (nemotron-3.5-lightning) took 20–65 s — a
            # small-talk tier that makes the operator wait a minute for "hi".
            # ⚠ Checked SEPARATELY, not as the first token: `_pick` returns the
            # first MODEL matching ANY token, so token order expresses no preference.
            small = _first_containing("gpt-oss-20b") or _pick_text(("8b", "7b", "30b"), models[-1])
            # Prefer Qwen3-Coder, then DeepSeek, then fall back to big
            coder = _pick(("qwen3-coder", "coder", "deepseek-r1", "deepseek"), big)
            return {"small": small, "big": big, "coder_big": coder}

        if prov_id == "github_models":
            big = _pick(("405b", "llama"), models[0])
            small = _pick(("mini", "phi"), models[-1])
            coder = _pick(("gpt-4o",), big)
            return {"small": small, "big": big, "coder_big": coder}

        if prov_id == "xai":
            big = _pick(("grok-3", "grok-2"), models[0])
            small = _pick(("mini",), models[-1])
            coder = _pick(("code", "coder"), big)
            return {"small": small, "big": big, "coder_big": coder}

        big = _pick(("405b", "120b", "90b", "72b", "70b", "67b", "34b", "32b"), models[0])
        # "small" earns its place next to "mini": without it mistral fell all the
        # way to `models[-1]` — pixtral-large-latest, a LARGE VISION model — as
        # the small-talk tier, while `mistral-small-latest` sat in the same list.
        # Measured across every provider: this token changes mistral and nothing
        # else (the ones with a dedicated branch never reach this line).
        small = _pick(("mini", "small", "8b", "7b", "3b", "2b", "1b"), models[-1])
        coder = _pick(("coder", "code", "deepseek-coder"), big)
        return {"small": small, "big": big, "coder_big": coder}

    def _persist_hybrid_router_assignments(self, router_cfg) -> None:
        """Persist current hybrid router slots to global config."""
        from navig.config import get_config_manager

        cfg_mgr = get_config_manager()
        global_cfg = dict(cfg_mgr.global_config or {})
        ai_cfg = dict(global_cfg.get("ai") or {})
        routing_cfg = dict(ai_cfg.get("routing") or {})

        routing_cfg["enabled"] = True
        if not routing_cfg.get("mode"):
            routing_cfg["mode"] = "rules_then_fallback"

        routing_cfg["models"] = {
            "small": {
                "provider": router_cfg.small.provider,
                "model": router_cfg.small.model,
                "defaults": {
                    "max_tokens": router_cfg.small.max_tokens,
                    "temperature": router_cfg.small.temperature,
                    "num_ctx": router_cfg.small.num_ctx,
                },
            },
            "big": {
                "provider": router_cfg.big.provider,
                "model": router_cfg.big.model,
                "defaults": {
                    "max_tokens": router_cfg.big.max_tokens,
                    "temperature": router_cfg.big.temperature,
                    "num_ctx": router_cfg.big.num_ctx,
                },
            },
            "coder_big": {
                "provider": router_cfg.coder_big.provider,
                "model": router_cfg.coder_big.model,
                "defaults": {
                    "max_tokens": router_cfg.coder_big.max_tokens,
                    "temperature": router_cfg.coder_big.temperature,
                    "num_ctx": router_cfg.coder_big.num_ctx,
                },
            },
        }
        ai_cfg["routing"] = routing_cfg
        cfg_mgr.update_global_config({"ai": ai_cfg})

    # ── Tier → LLM-mode mapping ─────────────────────────────────────────
    _TIER_TO_MODES: dict[str, list[str]] = {
        "small": ["small_talk"],
        "big": ["big_tasks"],
        "coder_big": ["coding"],
    }

    def _refresh_ai_runtime_after_router_update(self) -> None:
        """Best-effort refresh of router/client singletons after provider/model updates."""
        try:
            from navig.llm.routing.router import reset_router

            reset_router()
        except Exception:  # noqa: BLE001
            logger.debug("Failed to reset unified router singleton", exc_info=True)
        # Flush ConversationalAgent cache so next message gets a fresh agent
        # with the updated provider/model resolved through UnifiedRouter.
        try:
            flush_fn = getattr(self, "flush_conv_agents", None)
            if flush_fn is None:
                # Try via gateway reference (when self is not a ChannelRouter subclass)
                gw = getattr(self, "gateway", None)
                if gw is not None:
                    # `router`, not `channel_router`: NavigGateway does `self.router =
                    # ChannelRouter(self)`. "channel_router" appeared as an attribute name
                    # in exactly this one line and nowhere else in the tree, so this lookup
                    # returned None even when a gateway WAS reachable.
                    flush_fn = getattr(getattr(gw, "router", None), "flush_conv_agents", None)
            if callable(flush_fn):
                flush_fn()
        except Exception:  # noqa: BLE001
            logger.debug("Failed to flush ConversationalAgent cache", exc_info=True)

        try:
            from navig.llm.router import get_llm_router

            get_llm_router(force_new=True)
        except Exception:  # noqa: BLE001
            logger.debug("Failed to refresh llm router singleton", exc_info=True)

        try:
            from navig.agent.ai_client import get_ai_client

            client = get_ai_client()
            if hasattr(client, "_init_model_router"):
                client._init_model_router()
            if hasattr(client, "re_detect_provider"):
                client.re_detect_provider()
        except Exception:  # noqa: BLE001
            logger.debug("Failed to refresh ai client routing/provider state", exc_info=True)

    def _update_llm_mode_router(self, provider_id: str, tier_models: dict[str, str]) -> None:
        """Update the LLM Mode Router for the given tiers and persist to config.

        Parameters
        ----------
        provider_id:
            The canonical provider id (e.g. ``"openai"``).
        tier_models:
            Mapping of tier → model name, e.g.
            ``{"small": "gpt-4o-mini", "big": "gpt-4o", "coder_big": "gpt-4o"}``.
        """
        try:
            from navig.config import get_config_manager
            from navig.llm.router import get_llm_router

            router = get_llm_router()
            if not router:
                return

            for tier, model in tier_models.items():
                # Use class reference (self may be TelegramChannel, not mixin)
                for mode_name in TelegramCommandsMixin._TIER_TO_MODES.get(tier, []):
                    router.update_mode(mode_name, provider=provider_id, model=model)

            # Persist both llm_router.llm_modes and ai.default_provider in a single
            # call to avoid two-snapshot race conditions and double disk writes.
            all_modes = router.get_all_modes()
            cfg_mgr = get_config_manager()
            # Re-read from live config (not a stale local snapshot) for both keys.
            live_cfg = cfg_mgr.global_config or {}
            llm_router_cfg = dict(live_cfg.get("llm_router") or {})
            llm_router_cfg["llm_modes"] = all_modes
            ai_cfg = dict(live_cfg.get("ai") or {})
            ai_cfg["default_provider"] = provider_id
            cfg_mgr.update_global_config({"llm_router": llm_router_cfg, "ai": ai_cfg})
            self._refresh_ai_runtime_after_router_update()
        except Exception:  # noqa: BLE001
            logger.warning(
                "Failed to persist LLM mode router assignments for %s",
                provider_id,
                exc_info=True,
            )

    def _deactivate_provider(self, provider_id: str) -> None:
        """Clear all LLM mode router slots pointing at ``provider_id`` and persist.

        After this call every mode that was using the provider is reset to an
        empty provider/model so the router falls back to raw (no-AI) operation
        until a new provider is activated.
        """
        try:
            from navig.config import get_config_manager
            from navig.llm.router import get_llm_router

            router = get_llm_router()
            if not router:
                return

            all_modes = router.get_all_modes()
            for mode_name, mode_cfg in all_modes.items():
                if isinstance(mode_cfg, dict) and mode_cfg.get("provider") == provider_id:
                    router.update_mode(mode_name, provider="", model="")

            # Persist cleared state
            updated_modes = router.get_all_modes()
            cfg_mgr = get_config_manager()
            global_cfg = dict(cfg_mgr.global_config or {})
            llm_router_cfg = dict(global_cfg.get("llm_router") or {})
            llm_router_cfg["llm_modes"] = updated_modes
            cfg_mgr.update_global_config({"llm_router": llm_router_cfg})
            self._refresh_ai_runtime_after_router_update()
        except Exception:  # noqa: BLE001
            logger.debug(
                "Failed to deactivate provider %s from LLM mode router",
                provider_id,
                exc_info=True,
            )

    @error_handled
    @typing_context
    async def _show_provider_model_picker(
        self,
        chat_id: int,
        prov_id: str,
        page: int = 0,
        selected_tier: str = "s",
        message_id: int | None = None,
        show_models: bool = False,
    ) -> None:
        """Show tier-first model picker for a provider with edit-in-place pagination."""
        emoji, name = _ni("robot"), prov_id
        models: list[str] = []
        try:
            from navig.providers.registry import _INDEX as PROV_INDEX

            manifest = PROV_INDEX.get(prov_id)
            if manifest:
                emoji = manifest.emoji
                name = manifest.display_name
        except Exception:
            manifest = None

        models = await self._resolve_provider_models(prov_id, manifest=manifest)

        if not models:
            await self.send_message(
                chat_id, f"{_ni('warn')} {_tr('tg.cmd.no_models_for', provider=prov_id)}", parse_mode=None
            )
            return

        # Check API key status for banner display
        _key_missing = False
        _key_hint = ""
        if manifest and getattr(manifest, "requires_key", False):
            try:
                from navig.providers.verifier import verify_provider as _vp

                _vr = _vp(manifest)
                if not getattr(_vr, "key_detected", False):
                    vault_ok, _ = self._provider_vault_validation_status(manifest)
                    if not vault_ok:
                        _key_missing = True
                        env_hint = " / ".join(manifest.env_vars[:2]) if manifest.env_vars else ""
                        vault_hint = manifest.vault_keys[0] if manifest.vault_keys else ""
                        parts = [
                            p
                            for p in [env_hint, f"vault '{vault_hint}'" if vault_hint else ""]
                            if p
                        ]
                        _key_hint = " or ".join(parts) if parts else "provider config"
            except Exception:  # noqa: BLE001
                pass  # best-effort; display continues without banner

        # Resolve currently-assigned models for each tier
        # Priority 1: hybrid router (when active and assigned to this provider)
        current: dict = {"small": None, "big": None, "coder_big": None}
        try:
            from navig.agent.ai_client import get_ai_client

            router = get_ai_client().model_router
            if router and router.is_active:
                for tier in ("small", "big", "coder_big"):
                    slot = router.cfg.slot_for_tier(tier)
                    if slot.provider == prov_id and slot.model:
                        current[tier] = slot.model
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        # Priority 2: LLM Mode Router (written on every activation, even without hybrid)
        if any(v is None for v in current.values()):
            try:
                from navig.llm.router import get_llm_router

                lr = get_llm_router()
                if lr:
                    for tier, modes in TelegramCommandsMixin._TIER_TO_MODES.items():
                        if current[tier] is not None:
                            continue  # already filled by hybrid router
                        mc = lr.modes.get_mode(modes[0])
                        if (
                            mc
                            and getattr(mc, "model", None)
                            and getattr(mc, "provider", "") == prov_id
                        ):
                            current[tier] = mc.model
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        # Priority 3: curated defaults — always shown for ALL providers so users see what
        # models would be assigned even before explicitly activating the provider.
        if any(v is None for v in current.values()):
            try:
                _curated = TelegramCommandsMixin._select_curated_tier_defaults(prov_id, models)
                for tier in ("small", "big", "coder_big"):
                    if current[tier] is None and _curated.get(tier):
                        current[tier] = _curated[tier]
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        selected_tier = selected_tier if selected_tier in {"s", "b", "c"} else "s"
        tier_code_to_name = {"s": "small", "b": "big", "c": "coder_big"}
        tier_name = tier_code_to_name[selected_tier]

        _PAGE_SIZE = 20
        page_size = _PAGE_SIZE
        total_pages = max(1, (len(models) + page_size - 1) // page_size)
        page = min(max(0, page), total_pages - 1)
        start = page * page_size
        end = start + page_size
        page_models = models[start:end]

        # Show Activate / Deactivate button depending on live router state
        _is_active_prov = False
        try:
            from navig.llm.router import get_llm_router as _glr

            _lr = _glr()
            if _lr:
                _is_active_prov = any(
                    isinstance(v, dict) and v.get("provider") == prov_id
                    for v in _lr.get_all_modes().values()
                )
        except Exception:  # noqa: BLE001
            pass

        from navig.telegram import card_transport, model_picker_card

        card = model_picker_card.picker_card(
            prov_id=prov_id,
            name=name,
            emoji=emoji,
            models=page_models,
            start=start,
            page=page,
            total_pages=total_pages,
            current=current,
            selected_tier=tier_name,
            show_models=show_models,
            key_hint=_tr("tg.cmdx.models.key_hint", hint=_key_hint) if _key_missing else "",
            active=_is_active_prov,
        )
        keyboard_rows = card.keyboard()

        if message_id and await card_transport.edit_card(
            self, chat_id, message_id, card, keyboard=keyboard_rows
        ):
            return

        await card_transport.send_card(self, chat_id, card, keyboard=keyboard_rows)

    # ── Provider control surface: handler methods ────────────────────────

    async def _handle_provider_hybrid(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Hybrid routing — one-tap per-tier provider/model assignment.

        Session-only by default.  A "Save as default" button persists to config.
        """
        try:
            from navig.providers.discovery import (
                _get_current_tier_assignments,
                list_connected_providers,
            )
        except Exception:  # noqa: BLE001
            await self.send_message(chat_id, _tr("tg.cmd.provider_discovery_unavailable"), parse_mode=None)
            return

        providers = list_connected_providers()
        tier_assignments = _get_current_tier_assignments()

        # ── Session overrides ───────────────────────────────────────────
        session_overrides: dict = {}
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session_overrides = sm.get_all_session_overrides(chat_id, user_id)
        except Exception:  # noqa: BLE001
            pass

        tier_emoji = {"small": "⚡", "big": "🧠", "coder_big": "💻"}
        tier_label = {
            "small": _tr("tg.cmdx.tier.small"),
            "big": _tr("tg.cmdx.tier.big"),
            "coder_big": _tr("tg.cmdx.tier.code"),
        }

        # Check if hybrid router is active in the current process
        _hybrid_active = False
        try:
            from navig.agent.ai_client import get_ai_client

            _hr = get_ai_client().model_router
            if _hr and _hr.is_active:
                _hybrid_active = True
        except Exception:  # noqa: BLE001
            pass

        from navig.telegram import card_transport, routing_card

        tier_state: dict[str, tuple[str, str, bool]] = {}
        for tier in ("small", "big", "coder_big"):
            so_prov = session_overrides.get(f"tier_{tier}_provider", "")
            so_model = session_overrides.get(f"tier_{tier}_model", "")
            if so_prov and so_model:
                tier_state[tier] = (so_prov, so_model, True)
            elif tier in tier_assignments:
                prov_id, model = tier_assignments[tier]
                tier_state[tier] = (prov_id or "—", model or "—", False)

        tier_buttons = [
            (f"{tier_emoji[tier]} {tier_label[tier]}", f"hyb_tier_{tier}", None)
            for tier in ("small", "big", "coder_big")
        ]
        connected = [p for p in providers if p.connected and p.id != "airllm"]
        pick_buttons = [
            (f"{p.emoji} {p.display_name}", f"hyb_pick_{p.id}", None) for p in connected[:4]
        ]
        action_rows: list[list[tuple[str, str, str | None]]] = routing_card.button_rows(
            tier_buttons
        ) + routing_card.button_rows(pick_buttons, per_row=2)
        if not _hybrid_active:
            action_rows.append([(_tr("tg.cmdx.hyb.enable"), "hyb_enable", "primary")])
        if session_overrides:
            action_rows.append(
                [
                    (_tr("tg.cmdx.hyb.save_default"), "hyb_save", "primary"),
                    (_tr("tg.cmdx.hyb.reset_session"), "hyb_reset", None),
                ]
            )
        action_rows.append(
            [
                (_tr("tg.cmd.btn.back"), "nav:back", None),
                (_tr("tg.cmd.btn.close"), "prov_close", None),
            ]
        )

        card = routing_card.hybrid_card(
            tiers=tier_state,
            hybrid_active=_hybrid_active,
            buttons=action_rows,
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_provider_vision(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Vision model picker — select which model handles image analysis."""
        try:
            from navig.providers.capabilities import Capability
            from navig.providers.discovery import list_available_models, resolve_vision_model
        except Exception:  # noqa: BLE001
            await self.send_message(chat_id, _tr("tg.cmd.provider_discovery_unavailable"), parse_mode=None)
            return

        # Get session overrides for current resolution
        session_overrides: dict = {}
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session_overrides = sm.get_all_session_overrides(chat_id, user_id)
        except Exception:  # noqa: BLE001
            pass

        vision_models = list_available_models(capability=Capability.VISION, connected_only=True)
        current = resolve_vision_model(session_overrides)

        from navig.telegram import card_transport, routing_card

        def _safe_vis_callback_data(prov_id: str, model_name: str) -> str | None:
            prefix = f"vis_{prov_id}:"
            max_payload_bytes = 64 - len(prefix.encode("utf-8"))
            if max_payload_bytes <= 0:
                return None
            token = model_name
            while token and len(token.encode("utf-8")) > max_payload_bytes:
                token = token[:-1]
            if not token:
                return None
            return f"{prefix}{token}"

        model_buttons: list[tuple[str, str, str | None]] = []
        for m in vision_models[:12]:
            short = m.name.split("/")[-1].split(":")[-1]
            is_cur = current and current[0] == m.provider_id and current[1] == m.name
            check = " ✅" if is_cur else ""
            callback_data = _safe_vis_callback_data(m.provider_id, m.name)
            if not callback_data:
                continue
            model_buttons.append(
                (f"👁 {short}{check}", callback_data, "success" if is_cur else None)
            )

        action_rows: list[list[tuple[str, str, str | None]]] = []
        if session_overrides.get("vision_provider"):
            action_rows.append(
                [
                    (
                        routing_card.label("vision.card.clear", "Clear vision override"),
                        "vis_clear",
                        None,
                    )
                ]
            )
        action_rows.append(
            [
                (_tr("tg.cmd.btn.providers_back"), "nav:providers", None),
                (_tr("tg.cmd.btn.close"), "prov_close", None),
            ]
        )

        card = routing_card.vision_card(
            current=current,
            models=[{"name": m.name, "provider": m.provider_id} for m in vision_models],
            has_override=bool(session_overrides.get("vision_provider")),
            buttons=action_rows,
            model_buttons=routing_card.button_rows(model_buttons, per_row=1),
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_provider_show(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Show comprehensive routing state — config vs session overrides."""
        try:
            from navig.providers.discovery import (
                _get_active_provider,
                _get_current_tier_assignments,
                resolve_vision_model,
            )
        except Exception:  # noqa: BLE001
            await self.send_message(chat_id, _tr("tg.cmd.provider_discovery_unavailable"), parse_mode=None)
            return

        session_overrides: dict = {}
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session_overrides = sm.get_all_session_overrides(chat_id, user_id)
        except Exception:  # noqa: BLE001
            pass

        active_prov = _get_active_provider()
        tier_assignments = _get_current_tier_assignments()
        vision = resolve_vision_model(session_overrides)

        from navig.telegram import card_transport, routing_card

        effective: dict[str, tuple[str, str]] = {}
        for tier in ("small", "big", "coder_big"):
            so_prov = session_overrides.get(f"tier_{tier}_provider", "")
            so_model = session_overrides.get(f"tier_{tier}_model", "")
            if so_prov and so_model:
                effective[tier] = (so_prov, so_model)
            elif tier in tier_assignments:
                effective[tier] = tier_assignments[tier]

        action_rows: list[list[tuple[str, str, str | None]]] = [
            [
                (_tr("tg.cmdx.hyb.hybrid"), "pu_hybrid", "primary"),
                (_tr("tg.cmdx.hyb.vision"), "pu_vision", None),
            ]
        ]
        if session_overrides:
            action_rows.append([(_tr("tg.cmdx.hyb.reset_session"), "pu_reset_session", None)])
        action_rows.append(
            [
                (_tr("tg.cmd.btn.providers_back"), "nav:providers", None),
                (_tr("tg.cmd.btn.close"), "prov_close", None),
            ]
        )

        card = routing_card.routing_card(
            active_provider=active_prov or "",
            config=dict(tier_assignments),
            effective=effective,
            overrides=dict(session_overrides),
            vision=vision,
            buttons=action_rows,
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_provider_reset(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Clear all session overrides for current chat."""
        count = 0
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            count = sm.clear_session_overrides(chat_id, user_id)
        except Exception:  # noqa: BLE001
            pass

        if count > 0:
            lines = [
                _tr("tg.cmdx.reset.title"),
                "",
                _tr("tg.cmdx.reset.cleared_one" if count == 1 else "tg.cmdx.reset.cleared_many", count=count),
                _tr("tg.cmdx.reset.now_defaults"),
            ]
        else:
            lines = [
                _tr("tg.cmdx.reset.none_title"),
                "",
                _tr("tg.cmdx.reset.none_body"),
            ]

        keyboard: list[list[dict[str, str]]] = [
            [
                {"text": _tr("tg.cmd.btn.providers_back"), "callback_data": "nav:providers"},
                {"text": _tr("tg.cmd.btn.close"), "callback_data": "prov_close"},
            ]
        ]

        text_payload = "\n".join(lines)
        if message_id:
            if (
                await self.edit_message(
                    chat_id, message_id, text_payload, parse_mode="HTML", keyboard=keyboard
                )
                is not None
            ):
                return
        await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)

    async def _handle_models_reset(
        self,
        chat_id: int,
        user_id: int = 0,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """Reset model assignments to curated defaults for the active provider."""
        active_prov = ""
        try:
            from navig.providers.discovery import _get_active_provider

            active_prov = _get_active_provider()
        except Exception:  # noqa: BLE001
            pass

        if not active_prov:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.no_active_provider"),
                parse_mode=None,
            )
            return

        try:
            from navig.providers.registry import get_provider as _gp

            manifest = _gp(active_prov)
        except Exception:  # noqa: BLE001
            manifest = None

        models = await self._resolve_provider_models(active_prov, manifest=manifest)
        if not models:
            await self.send_message(
                chat_id,
                f"⚠️ {_tr('tg.cmd.no_models_for', provider=active_prov)}",
                parse_mode=None,
            )
            return

        defaults = self._select_curated_tier_defaults(active_prov, models)
        self._update_llm_mode_router(active_prov, defaults)

        # Also update hybrid router if available
        try:
            from navig.agent.ai_client import get_ai_client

            router = get_ai_client().model_router
            if router and router.is_active:
                for tier, model in defaults.items():
                    slot = router.cfg.slot_for_tier(tier)
                    slot.provider = active_prov
                    slot.model = model
                self._persist_hybrid_router_assignments(router.cfg)
        except Exception:  # noqa: BLE001
            pass

        self._refresh_ai_runtime_after_router_update()

        def _short(m: str) -> str:
            return m.split("/")[-1].split(":")[-1] if m else "—"

        lines = [
            _tr("tg.cmdx.prov.models_reset", provider=active_prov),
            "",
            _tr("tg.cmdx.models.line_small", model=_short(defaults.get("small", ""))),
            _tr("tg.cmdx.models.line_big", model=_short(defaults.get("big", ""))),
            _tr("tg.cmdx.models.line_code", model=_short(defaults.get("coder_big", ""))),
            "",
            _tr("tg.cmdx.models.saved_note"),
        ]

        keyboard: list[list[dict[str, str]]] = [
            [
                {"text": _tr("tg.cmd.btn.providers"), "callback_data": "nav:providers"},
                {"text": _tr("tg.cmd.btn.models"), "callback_data": "nav:models"},
            ],
            [{"text": _tr("tg.cmd.btn.close"), "callback_data": "prov_close"}],
        ]

        text_payload = "\n".join(lines)
        if message_id:
            if (
                await self.edit_message(
                    chat_id, message_id, text_payload, parse_mode="HTML", keyboard=keyboard
                )
                is not None
            ):
                return
        await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)

    # ── End Provider control surface ─────────────────────────────────────

    async def _handle_providers_and_models(
        self,
        chat_id: int,
        user_id: int = 0,
        is_group: bool = False,
        message_id: int | None = None,
    ) -> None:
        """Combined view: model routing table + AI provider hub.

        ``message_id`` is accepted (and unused — the view sends fresh messages) so the
        settings nav call ``method(chat_id, user_id, is_group, message_id=…)`` binds:
        without it the TypeError fallback re-ran this as ``method(chat_id)`` and every
        provider preference was read for user 0.
        """
        await self._handle_models_command(chat_id, user_id)
        await self._handle_providers(chat_id, user_id)

    # -- Diagnostics -----------------------------------------------------------

    async def _handle_version(self, chat_id: int) -> None:
        """Show NAVIG version info and active host (/version)."""
        import sys

        lines = ["<b>NAVIG</b>"]
        try:
            import navig as _navig_pkg

            ver = getattr(_navig_pkg, "__version__", "unknown")
            lines.append(_tr("tg.cmdx.version.version", ver=ver))
        except Exception as e:
            lines.append(_tr("tg.cmdx.version.unknown", err=e))

        lines.append(f"Python: <code>{sys.version.split()[0]}</code>")

        # Active host
        try:
            from navig.config import get_config_manager

            active_host = get_config_manager().get_active_host() or "—"
            lines.append(_tr("tg.cmdx.version.host", host=html.escape(str(active_host))))
        except Exception as _host_exc:  # noqa: BLE001
            logger.debug("active host lookup skipped for /debug: %s", _host_exc)

        # Platform
        import platform

        lines.append(
            _tr("tg.cmdx.version.platform", platform=f"{platform.system()} {platform.machine()}")
        )

        await self.send_message(chat_id, "\n".join(lines), parse_mode="HTML")

    async def _handle_debug(self, chat_id: int) -> None:
        """Show daemon debug info (/debug)."""
        import sys

        lines = ["<b>Debug</b>\n"]
        lines.append(f"Python: <code>{sys.version.split()[0]}</code>")
        try:
            import navig as _navig_pkg

            lines.append(f"navig pkg: <code>{getattr(_navig_pkg, '__file__', 'unknown')}</code>")
            lines.append(f"version: <code>{getattr(_navig_pkg, '__version__', 'unknown')}</code>")
        except Exception as e:
            lines.append(f"navig: - <code>{e}</code>")
        try:
            from navig.platform import paths as _paths
            from navig.vault import get_vault

            v = get_vault()
            count = len(v.list()) if hasattr(v, "list") else "?"
            lines.append(f"vault: - <code>{count} entries</code> ({_paths.vault_dir()})")
        except Exception as e:
            try:
                from navig.platform import paths as _paths

                vpath = str(_paths.vault_dir())
            except Exception:
                vpath = "?"
            lines.append(f"vault: - <code>{e}</code> - path: <code>{vpath}</code>")
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                s_list = sm.list_sessions() if hasattr(sm, "list_sessions") else []
                lines.append(f"sessions: <code>{len(s_list)} loaded</code>")
            except Exception:
                lines.append("sessions: -")
        try:
            from navig.gateway.channels.telegram_voice import _HAS_VOICE as _hv

            lines.append(f"HAS_VOICE: <code>{_hv}</code>")
        except Exception:
            lines.append("HAS_VOICE: <code>unknown</code>")
        lines.append(f"HAS_KEYBOARDS: <code>{_HAS_KEYBOARDS}</code>")
        lines.append(f"HAS_SESSIONS: <code>{_HAS_SESSIONS}</code>")
        pp = os.environ.get("PYTHONPATH", "(not set)")
        lines.append(f"PYTHONPATH: <code>{pp}</code>")
        try:
            from navig.vault.resolver import resolve_secret

            dg = resolve_secret(
                ["DEEPGRAM_KEY", "DEEPGRAM_API_KEY"],
                ["deepgram/api_key", "deepgram/api-key", "deepgram_api_key"],
            )
        except Exception:
            dg = os.environ.get("DEEPGRAM_KEY") or os.environ.get("DEEPGRAM_API_KEY")
        lines.append(f"DEEPGRAM_KEY: <code>{'set' if dg else 'missing'}</code>")
        await self.send_message(chat_id, "\n".join(lines))

    @rate_limited
    @error_handled
    async def _handle_trace(
        self,
        chat_id: int,
        user_id: int,
        message_id: int | None = None,
    ) -> dict | None:
        """Show recent activity snapshot (/trace) — as a card.

        Covers: LLM bridge · recent messages · session state · daemon warnings · vault.
        """
        from navig.telegram import card_transport, trace_card

        now_utc = datetime.now(timezone.utc)
        bridge_online, bridge_url = await self._probe_bridge_grid()

        tiers: list[tuple[str, str]] = []
        if self._is_debug_mode(user_id):
            try:
                from navig.llm.router import get_llm_router

                llm_router = get_llm_router()
                _TIER_NAMES = {
                    "small_talk": _tr("tg.cmdx.tier.small"),
                    "big_tasks": _tr("tg.cmdx.tier.big"),
                    "coding": _tr("tg.cmdx.tier.code"),
                }
                if llm_router:
                    for mode_name, label in _TIER_NAMES.items():
                        mode = llm_router.modes.get_mode(mode_name)
                        if not mode:
                            continue
                        tiers.append(
                            (
                                label,
                                f"{getattr(mode, 'provider', '?')}:{getattr(mode, 'model', '?')}",
                            )
                        )
            except Exception as exc:  # noqa: BLE001 — the trace renders without it
                logger.debug("trace tier list skipped: %s", exc)

        # -- Session messages - triple-fallback (DUP-10 fix: extracted helper) -
        session_messages = self._load_recent_messages(user_id, chat_id=chat_id)
        all_sessions_count = 0
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                all_sessions_count = len(sm._sessions)  # _sessions is the private backing dict
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        recent: list[dict] = []
        for msg in session_messages[-8:]:
            raw_content = str(msg.get("content") or "").replace("\n", " ").strip()
            preview = (
                raw_content if len(raw_content) <= 64 else raw_content[:64].rsplit(" ", 1)[0] + "…"
            ) or "(empty)"
            ts_raw = msg.get("timestamp") or msg.get("ts") or ""
            stamp = ""
            if ts_raw:
                try:
                    if isinstance(ts_raw, (int, float)):
                        stamp = datetime.fromtimestamp(ts_raw, tz=timezone.utc).strftime("%H:%M")
                    else:
                        stamp = str(ts_raw)[:5]
                except Exception:  # noqa: BLE001
                    stamp = ""
            recent.append({"role": msg.get("role", "?"), "preview": preview, "time": stamp})

        if hasattr(self, "_get_user_tier_pref"):
            tier = self._get_user_tier_pref(chat_id, user_id)
        else:
            tier = self._user_model_prefs.get(user_id, "")
        tier_label = {
            "small": "fast",
            "big": "smart",
            "coder_big": "coder",
            "": "auto",
        }.get(tier, tier)
        active_host = "?"
        try:
            from navig.config import get_config_manager

            active_host = get_config_manager().get_active_host() or "?"
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        voice_label = "?"
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                _voice = sm.get_session_metadata(chat_id, user_id, "voice_replies_enabled", None)
                if _voice is not None:
                    voice_label = "on" if _voice else "off"
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        # -- Daemon log warnings ------------------------------------------------
        # debug.log lives at debug_log_path() = log_dir()/debug.log, NEVER ~/.navig.
        # Reading ~/.navig/debug.log was the #192 decoy — a 0-byte file the logger
        # never writes.
        try:
            from navig.platform.paths import debug_log_path as _debug_log_path
            from navig.platform.paths import log_dir as _log_dir

            _log_candidates = [
                str(_debug_log_path()),
                str(_log_dir() / "daemon.log"),
                "/var/log/navig/daemon.log",
                "/var/log/navig-daemon.log",
            ]
        except Exception:
            _log_candidates = [
                "/var/log/navig/daemon.log",
                "/var/log/navig-daemon.log",
            ]

        daemon_issues: list[str] = []
        for _log_path in _log_candidates:
            if not os.path.exists(_log_path):
                continue
            try:
                with open(_log_path, encoding="utf-8", errors="replace") as fh:
                    _tail = fh.readlines()[-50:]
                _kw = (
                    "warning",
                    "error",
                    "could not",
                    "permission denied",
                    "no such file",
                    "failed",
                    "critical",
                )
                # Every candidate, not the first that exists: debug.log is nearly
                # always present, and the daemon service writes to daemon.log — a
                # `break` here meant daemon.log was never read.
                daemon_issues.extend(
                    ln.strip() for ln in _tail if any(kw in ln.lower() for kw in _kw)
                )
            except OSError:
                pass  # best-effort cleanup

        try:
            from navig.vault import get_vault

            _v = get_vault()
            _items = _v.list() if hasattr(_v, "list") else []
            vault_msg = f"{len(_items)} entries"
        except Exception as _ve:
            vault_msg = f"unavailable — {str(_ve)[:60]}"

        # ── Latency X-ray: the last 20 turns as stage bars ──────────────────
        latency: list[str] = []
        try:
            from navig.agent.turn_latency import read_last, render_trace_block
            from navig.gateway.session_manager import NavigSessionKey

            def _this_conversation(key: str) -> bool:
                # The ledger is process-wide (other chats, CLI and mission runs);
                # show only the turns this caller is asking about.
                info = NavigSessionKey.parse(key)
                if info.get("channel") != "telegram":
                    return False
                peer = str(user_id) if info.get("peer_kind") == "dm" else str(chat_id)
                return info.get("peer_id") == peer

            latency = render_trace_block(
                trace_card.LATENCY_BUDGET,
                read_last(20, session_filter=_this_conversation),
                width=24,
            ) or []
        except Exception as exc:  # noqa: BLE001 — the trace must render without it
            logger.debug("trace latency block skipped: %s", exc)

        card = trace_card.trace_card(
            bridge_online=bridge_online,
            bridge_url=bridge_url,
            messages=len(session_messages),
            sessions=all_sessions_count,
            tier=tier_label,
            host=active_host,
            voice=voice_label,
            vault=vault_msg,
            tiers=tiers,
            recent=recent,
            warnings=daemon_issues[-5:],
            latency=latency,
            now=now_utc,
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return None
        return await card_transport.send_card(self, chat_id, card)

    def _load_recent_messages(self, user_id: int, chat_id: int = 0) -> list:
        """Load recent session messages via three fallback paths.

        1. SessionManager in-memory cache
        2. navig.agent.memory module
        3. msg_trace.jsonl file

        Returns a list of ``{"role": ..., "content": ...}`` dicts.
        """
        # BUG-15 fix: chat_id was previously referenced but not in scope (NameError
        # silently swallowed by the except block, always falling through to fallback).
        _chat_id = chat_id or user_id  # DM: chat_id == user_id
        if _HAS_SESSIONS:
            try:
                sm = get_session_manager()
                # Use the real session object via the public API
                raw_session = sm.get_session(_chat_id, user_id)
                if raw_session is not None:
                    return list(raw_session.messages or [])
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

        try:
            from navig.agent.memory import get_memory

            mem = get_memory()
            if hasattr(mem, "get_recent"):
                return mem.get_recent(user_id=str(user_id), limit=8) or []
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        trace_file = msg_trace_path()
        if not trace_file.exists():
            return []
        try:
            messages = []
            with open(trace_file, encoding="utf-8") as _f:
                for raw in _f.readlines()[-8:]:
                    try:
                        entry = json.loads(raw)
                        messages.append(
                            {
                                "role": entry.get("role") or entry.get("type", "?"),
                                "content": entry.get("content") or entry.get("text") or "",
                            }
                        )
                    except Exception:  # noqa: BLE001
                        pass  # best-effort; failure is non-critical
            return messages
        except Exception:
            return []

    # -- Model tier commands ---------------------------------------------------

    async def _handle_tier_command(self, chat_id: int, user_id: int, cmd: str) -> None:
        """Handle /big /small /coder /auto - set or clear persistent model tier."""
        tier_map = {
            "/big": ("big", "- " + _tr("tg.cmdx.tier.big"), _tr("tg.cmd.tier_note_big")),
            "/small": (
                "small",
                "- " + _tr("tg.cmdx.tier.small"),
                _tr("tg.cmd.tier_note_small"),
            ),
            "/coder": (
                "coder_big",
                "- " + _tr("tg.cmdx.tier.coder"),
                _tr("tg.cmd.tier_note_coder"),
            ),
            "/auto": ("", "- " + _tr("tg.cmdx.tier.auto"), _tr("tg.cmd.tier_note_auto")),
        }
        tier_key, label, note = tier_map[cmd]
        if hasattr(self, "_set_user_tier_pref"):
            self._set_user_tier_pref(chat_id, user_id, tier_key)
        else:
            if tier_key:
                self._user_model_prefs[user_id] = tier_key
            elif user_id in self._user_model_prefs:
                del self._user_model_prefs[user_id]
        await self.send_message(
            chat_id,
            f"{label} - {note}\n{_tr('tg.cmd.send_normally')}",
            parse_mode=None,
        )

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_restart(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        arg: str,
    ) -> None:
        """/restart [target] - restart the NAVIG engine, or a docker container by name."""
        DAEMON_ALIASES = {
            "daemon",
            "navig",
            "navig-daemon",
            "navig_daemon",
            "svc",
            "service",
            "",
        }
        target = (arg or "").strip().lower()

        if target in DAEMON_ALIASES:
            # Dynamic countdown: send initial message then edit it each second
            msg = await self.send_message(
                chat_id, _tr("tg.cmd.restart_3s"), parse_mode=None
            )
            msg_id = (msg or {}).get("message_id")
            for remaining in (2, 1):
                await asyncio.sleep(1)
                if msg_id:
                    await self.edit_message(
                        chat_id,
                        msg_id,
                        _tr("tg.cmd.restarting_in", seconds=remaining),
                        parse_mode=None,
                    )
            await asyncio.sleep(1)
            if msg_id:
                await self.edit_message(
                    chat_id,
                    msg_id,
                    _tr("tg.cmd.restarting_now"),
                    parse_mode=None,
                )
            # One restart path for every surface (deck, NAVIG OS, here): on Windows
            # the on-demand scheduled task, never a restarter spawned inside the
            # daemon's own tree — that one dies mid-stop and leaves autostart off.
            from navig.telegram import engine_actions

            await engine_actions.restart_daemon(self, chat_id, msg_id, user_id)
        else:
            await self._handle_cli_command(chat_id, user_id, metadata, f"docker restart {arg}")

    # -- Audio / settings menus ------------------------------------------------

    async def _handle_audio_menu(
        self,
        chat_id: int,
        user_id: int,
        is_group: bool = False,
        message_id: int | None = None,
    ) -> None:
        """Send the /audio response-mode panel."""
        if not _HAS_KEYBOARDS or not _HAS_SESSIONS:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.audio_settings_unavailable"),
                parse_mode=None,
            )
            return

        sm = get_session_manager()
        session = sm.get_or_create_session(chat_id, user_id, is_group)
        keyboard_rows = build_audio_keyboard(session)
        keyboard_rows = list(keyboard_rows)
        keyboard_rows.append(
            [
                {"text": _tr("tg.cmd.btn.back"), "callback_data": "nav:back"},
                {"text": _tr("status.button.home"), "callback_data": "nav:home"},
            ]
        )
        if message_id:
            await self.edit_message(
                chat_id,
                message_id,
                _audio_header_text(session),
                parse_mode="HTML",
                keyboard=keyboard_rows,
            )
            return
        sent = await self.send_message(chat_id, _audio_header_text(session), keyboard=keyboard_rows)
        if sent and isinstance(sent, dict):
            self._get_navigation_state(chat_id)["message_id"] = sent.get("message_id")

    async def _handle_voice_menu(
        self,
        chat_id: int,
        user_id: int,
        is_group: bool = False,
        message_id: int | None = None,
    ) -> None:
        """Send the /voice provider picker (provider -> model -> voice/speed/format)."""
        if _HAS_AUDIO_MENU:
            try:
                cfg = _load_audio_config(user_id)
                keyboard = list(_audio_screen_a_kb(cfg))
                keyboard.append(
                    [
                        {"text": _tr("tg.cmd.btn.back"), "callback_data": "nav:back"},
                        {"text": _tr("status.button.home"), "callback_data": "nav:home"},
                    ]
                )
                if message_id:
                    await self.edit_message(
                        chat_id,
                        message_id,
                        _audio_screen_a_text(cfg),
                        parse_mode="HTML",
                        keyboard=keyboard,
                    )
                else:
                    sent = await self.send_message(
                        chat_id,
                        _audio_screen_a_text(cfg),
                        keyboard=keyboard,
                    )
                    if sent and isinstance(sent, dict):
                        self._get_navigation_state(chat_id)["message_id"] = sent.get("message_id")
                return
            except Exception as _am_err:
                logger.debug("Deep audio menu failed, falling back: %s", _am_err)

        await self._handle_audio_menu(chat_id, user_id, is_group, message_id=message_id)

    # Backward-compat alias
    _handle_settings_menu = _handle_audio_menu

    async def _handle_provider_voice(
        self,
        chat_id: int,
        user_id: int,
        is_group: bool = False,
        message_id: int | None = None,
    ) -> None:
        """/provider_voice — Voice API key status panel (Deepgram, ElevenLabs)."""
        _VOICE_PROVIDERS = [
            {
                "id": "deepgram",
                "label": "Deepgram",
                "role": "STT + TTS",
                "env_keys": ("DEEPGRAM_API_KEY", "DEEPGRAM_KEY"),
            },
            {
                "id": "elevenlabs",
                "label": "ElevenLabs",
                "role": "TTS",
                "env_keys": ("ELEVENLABS_API_KEY", "XI_API_KEY"),
            },
        ]

        import os

        # Resolve vault availability
        vault = None
        try:
            from navig.vault import get_vault as _gv

            vault = _gv()
        except Exception:  # noqa: BLE001
            pass

        def _has_key(prov: dict) -> bool:
            """Return True if a key exists in vault or env."""
            if vault is not None:
                try:
                    cred = vault.get(prov["id"])
                    if cred is not None:
                        return True
                except Exception:  # noqa: BLE001
                    pass
            for env_key in prov["env_keys"]:
                if os.environ.get(env_key, "").strip():
                    return True
            return False

        lines = [_tr("tg.cmdx.voiceprov.title"), ""]
        lines.append(_tr("tg.cmdx.voiceprov.legend"))
        lines.append("")

        keyboard_rows: list[list[dict]] = []
        for prov in _VOICE_PROVIDERS:
            has = _has_key(prov)
            status = "\u2705" if has else "\U0001f512"
            lines.append(f"{status} <b>{prov['label']}</b> \u2014 <code>{prov['role']}</code>")
            if not has:
                lines.append("  " + _tr("tg.cmdx.voiceprov.no_key"))
                cb = f"voice_prov_add:{prov['id']}"
            else:
                lines.append("  " + _tr("tg.cmdx.voiceprov.stored"))
                cb = f"voice_prov_check:{prov['id']}"
            keyboard_rows.append(
                [
                    {
                        "text": f"{status} {prov['label']}",
                        "callback_data": cb,
                    }
                ]
            )

        lines.append("")
        lines.append(_tr("tg.cmdx.voiceprov.tap"))

        keyboard_rows.append(
            [
                {"text": _tr("tg.cmd.btn.voice_settings"), "callback_data": "st_goto_voice"},
                {"text": _tr("card.close"), "callback_data": "st_close"},
            ]
        )

        text = "\n".join(lines)
        if message_id:
            await self.edit_message(
                chat_id, message_id, text, parse_mode="HTML", keyboard=keyboard_rows
            )
        else:
            sent = await self.send_message(chat_id, text, keyboard=keyboard_rows)
            if sent and isinstance(sent, dict):
                self._get_navigation_state(chat_id)["message_id"] = sent.get("message_id")

    async def _handle_settings_hub(
        self,
        chat_id: int,
        user_id: int,
        is_group: bool = False,
        message_id: int | None = None,
    ) -> None:
        """Send the /settings pro hub - main navigation panel."""
        if not _HAS_KEYBOARDS or not _HAS_SESSIONS:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.settings_hub_unavailable"),
                parse_mode=None,
            )
            return

        sm = get_session_manager()
        session = sm.get_or_create_session(chat_id, user_id, is_group)
        keyboard_rows = build_settings_hub_keyboard(session)
        keyboard_rows = list(keyboard_rows)
        keyboard_rows.append(
            [
                {"text": _tr("tg.cmd.btn.back"), "callback_data": "nav:back"},
                {"text": _tr("status.button.home"), "callback_data": "nav:home"},
            ]
        )
        if message_id:
            await self.edit_message(
                chat_id,
                message_id,
                _settings_hub_text(session),
                parse_mode="HTML",
                keyboard=keyboard_rows,
            )
            return
        sent = await self.send_message(chat_id, _settings_hub_text(session), keyboard=keyboard_rows)
        if sent and isinstance(sent, dict):
            self._get_navigation_state(chat_id)["message_id"] = sent.get("message_id")

    # -- Formatting & Reasoning -------------------------------------------------

    async def _handle_format(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
    ) -> None:
        """/format [text] — convert Markdown to Telegram Unicode format."""
        from navig.gateway.channels.telegram_formatter import (
            MarkdownFormatter,
            get_formatter_store,
        )

        store = get_formatter_store()
        prefs = store.get(user_id)
        formatter = MarkdownFormatter()

        # Strip the command prefix so bare /format shows settings panel
        text_arg = (
            text[len("/format") :].strip() if text.lower().startswith("/format") else text.strip()
        )

        if not text_arg:
            # Show settings panel if no text provided
            from navig.gateway.channels.telegram_formatter import (
                build_formatter_settings_keyboard,
            )

            keyboard = build_formatter_settings_keyboard(prefs)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.format_settings"),
                parse_mode="HTML",
                keyboard=keyboard,
            )
            return

        chunks = formatter.convert_chunked(text_arg, prefs)  # text_arg stripped above
        for i, chunk in enumerate(chunks):
            # Stop at the first rejection instead of carrying on. Firing N sends
            # back to back is exactly what earns a 429, and continuing past a
            # rejected chunk delivers 1, 3, 4 — output that reads as complete and
            # is missing its middle. A short prefix is visibly cut off.
            if await self.send_message(chat_id, chunk, parse_mode=None) is None:
                logger.error(
                    "/format: reply TRUNCATED — chunk %d of %d was not delivered "
                    "(send failed or was withheld); %d already delivered.",
                    i + 1,
                    len(chunks),
                    i,
                )
                break

    async def _handle_think(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
    ) -> None:
        """/think <topic> — reason via LLM, output in paginated cards."""
        topic = text[len("/think") :].strip() if text.lower().startswith("/think") else text.strip()
        if not topic:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.think_usage"),
                parse_mode="HTML",
            )
            return

        await self.send_typing(chat_id)

        # Call LLM via on_message routing
        llm_text = ""
        if self.on_message:
            try:
                llm_text = await self.on_message(
                    channel="telegram",
                    user_id=str(user_id),
                    message=f"Think step by step about: {topic}",
                    metadata=metadata,
                )
            except Exception as exc:
                logger.warning("_handle_think LLM error: %s", exc)

        if not llm_text:
            await self.send_message(
                chat_id, _tr("tg.cmd.think_failed"), parse_mode=None
            )
            return

        from navig.gateway.channels.telegram_keyboards import strip_explore_marker
        from navig.gateway.channels.telegram_navigator import CardNavigator

        llm_text = strip_explore_marker(llm_text)
        nav = CardNavigator(self)
        await nav.create(chat_id=chat_id, user_id=user_id, topic=topic, llm_text=llm_text)

    async def _handle_refine_cmd(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
    ) -> None:
        """/refine [text] — start the AI clarification + refinement loop."""
        topic = (
            text[len("/refine") :].strip() if text.lower().startswith("/refine") else text.strip()
        )
        if not topic:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.refine_usage"),
                parse_mode="HTML",
            )
            return

        from navig.gateway.channels.telegram_refiner import RefinementEngine

        engine = RefinementEngine(self)
        await engine.start(
            chat_id=chat_id,
            user_id=user_id,
            text=topic,
            topic="",
        )

    async def _handle_ip(self, chat_id: int, **_: Any) -> None:
        """Return the server's public IP address."""
        import asyncio
        import socket

        lines: list[str] = []

        # Local hostname / internal IP
        try:
            hostname = socket.gethostname()
            local_ip = socket.gethostbyname(hostname)
            lines.append(_tr("tg.cmdx.ip.hostname", value=hostname))
            lines.append(_tr("tg.cmdx.ip.local", value=local_ip))
        except Exception:
            pass

        # Public IP — try multiple sources with a short timeout
        public_ip: str | None = None
        sources = [
            "https://ifconfig.me/ip",
            "https://api.ipify.org",
            "https://checkip.amazonaws.com",
        ]
        try:
            import aiohttp

            async with aiohttp.ClientSession() as session:
                for url in sources:
                    try:
                        async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                            if resp.status == 200:
                                public_ip = (await resp.text()).strip()
                                break
                    except Exception:
                        continue
        except ImportError:
            # fallback: subprocess curl
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl",
                    "-s",
                    "--max-time",
                    "5",
                    sources[0],
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                stdout, _ = await communicate_or_kill(proc, 8)
                public_ip = (stdout or b"").decode().strip()
            except Exception:
                pass

        if public_ip:
            lines.append(_tr("tg.cmdx.ip.public", value=public_ip))
        else:
            lines.append(_tr("tg.cmdx.ip.public_unavailable"))

        await self.send_command_output(
            chat_id,
            _tr("tg.cmdx.ip.title") + "\n\n" + "\n".join(lines),
            command="ip",
            ai_hint="Server IP information. Preserve hostname and IP addresses exactly.",
            parse_mode="HTML",
        )

    async def _handle_weather(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
    ) -> None:
        """/weather [city] — show current weather via wttr.in."""
        city = (
            text[len("/weather") :].strip() if text.lower().startswith("/weather") else text.strip()
        )
        if city:
            import re as _re

            safe_city = _re.sub(r"[^A-Za-z0-9\s\-]", "", city).strip().replace(" ", "+")
            url = f"wttr.in/{safe_city}?format=4"
        else:
            url = "wttr.in/?format=4"

        await self._handle_cli_command(
            chat_id,
            user_id,
            metadata or {},
            f"run \"curl -s '{url}'\"",
        )

    async def _handle_dns(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
        message_id: int | None = None,
    ) -> None:
        """/dns <domain> — cross-platform DNS lookup via stdlib + nslookup."""
        import asyncio
        import socket
        import subprocess

        raw = text[len("/dns") :].strip() if text.lower().startswith("/dns") else text.strip()
        domain = raw.split()[0] if raw else ""
        if not domain:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.dns_usage"),
                parse_mode="HTML",
            )
            return

        ipv4: list[str] = []
        ipv6: list[str] = []
        try:
            for res in socket.getaddrinfo(domain, None):
                ip = res[4][0]
                if ":" in ip:
                    if ip not in ipv6:
                        ipv6.append(ip)
                else:
                    if ip not in ipv4:
                        ipv4.append(ip)
        except socket.gaierror as exc:
            from navig.telegram import card_transport, nettools_card

            card = nettools_card.dns_failure_card(domain, str(exc))
            if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
                return
            await card_transport.send_card(self, chat_id, card)
            return

        # ── MX via nslookup ───────────────────────────────────────────────────
        from navig.telegram import card_transport, nettools_card

        mx_records: list[tuple[int, str]] = []
        mx_checked = False
        try:
            proc = await asyncio.create_subprocess_exec(
                "nslookup",
                "-type=MX",
                domain,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            stdout, _ = await communicate_or_kill(proc, 8)
            mx_records = nettools_card.parse_nslookup_mx(stdout.decode(errors="replace"))
            mx_checked = True
        except Exception:
            pass

        # ── TXT (SPF and friends) via nslookup ────────────────────────────────
        txt_records: list[str] = []
        txt_checked = False
        try:
            proc2 = await asyncio.create_subprocess_exec(
                "nslookup",
                "-type=TXT",
                domain,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            stdout2, _ = await communicate_or_kill(proc2, 8)
            txt_records = nettools_card.parse_nslookup_txt(stdout2.decode(errors="replace"))
            txt_checked = True
        except Exception:
            pass

        card = nettools_card.dns_card(
            domain,
            ipv4=ipv4,
            ipv6=ipv6,
            mx=mx_records,
            txt=txt_records,
            mx_checked=mx_checked,
            txt_checked=txt_checked,
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_ssl(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
        message_id: int | None = None,
    ) -> None:
        """/ssl <domain> — inspect SSL certificate via Python ssl module."""
        import asyncio
        import datetime
        import socket
        import ssl

        raw = text[len("/ssl") :].strip() if text.lower().startswith("/ssl") else text.strip()
        part = raw.split()[0] if raw else ""
        if not part:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.ssl_usage"),
                parse_mode="HTML",
            )
            return

        if ":" in part:
            domain, _, port_s = part.rpartition(":")
            port = int(port_s) if port_s.isdigit() else 443
        else:
            domain, port = part, 443

        def _fmt_cert_date(s: str) -> str:
            """'Mar 30 08:35:08 2026 GMT' → 'Mar 30, 2026' (cross-platform)."""
            try:
                dt = datetime.datetime.strptime(s.strip(), "%b %d %H:%M:%S %Y %Z")
                return f"{dt.strftime('%b')} {dt.day}, {dt.year}"
            except Exception:
                return s

        from navig.telegram import card_transport, nettools_card

        async def _deliver(card: Any) -> None:
            if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
                return
            await card_transport.send_card(self, chat_id, card)

        try:
            ctx = ssl.create_default_context()
            loop = asyncio.get_event_loop()
            conn = await loop.run_in_executor(
                None,
                lambda: ctx.wrap_socket(
                    socket.create_connection((domain, port), timeout=8),
                    server_hostname=domain,
                ),
            )
            cert = conn.getpeercert()
            conn.close()

            subject = dict(x[0] for x in cert.get("subject", []))
            issuer = dict(x[0] for x in cert.get("issuer", []))
            not_before = cert.get("notBefore", "?")
            not_after = cert.get("notAfter", "?")
            san_all = cert.get("subjectAltName", [])
            dns_names = [v for t, v in san_all if t == "DNS"]

            cn = subject.get("commonName", "?")
            org_issuer = issuer.get("organizationName", issuer.get("commonName", "?"))

            days_left: int | None = None
            try:
                exp = datetime.datetime.strptime(not_after.strip(), "%b %d %H:%M:%S %Y %Z").replace(
                    tzinfo=datetime.timezone.utc
                )
                days_left = (exp - datetime.datetime.now(datetime.timezone.utc)).days
            except Exception:
                days_left = None

            await _deliver(
                nettools_card.ssl_card(
                    domain,
                    port=port,
                    common_name=cn,
                    issuer=org_issuer,
                    not_before=_fmt_cert_date(not_before),
                    not_after=_fmt_cert_date(not_after),
                    sans=dns_names,
                    days_left=days_left,
                )
            )

        except ssl.SSLCertVerificationError as exc:
            await _deliver(
                nettools_card.ssl_failure_card(
                    domain, _tr("tg.cmdx.ssl.verification_failed", error=exc), port=port
                )
            )
        except (ssl.SSLError, OSError) as exc:
            await _deliver(nettools_card.ssl_failure_card(domain, str(exc), port=port))


    async def _handle_whois(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
        message_id: int | None = None,
    ) -> dict | None:
        """/whois <domain> — raw socket WHOIS (port 43), answered as a card."""
        import asyncio
        import socket as _socket

        from navig.telegram import card_transport, whois_card

        raw = text[len("/whois") :].strip() if text.lower().startswith("/whois") else text.strip()
        domain = raw.split()[0] if raw else ""
        if not domain:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.whois_usage"),
                parse_mode="HTML",
            )
            return

        # ── WHOIS server selection ────────────────────────────────────────────
        tld = domain.rsplit(".", 1)[-1].lower() if "." in domain else "com"
        _WHOIS_SERVERS: dict[str, str] = {
            "com": "whois.verisign-grs.com",
            "net": "whois.verisign-grs.com",
            "org": "whois.pir.org",
            "io": "whois.nic.io",
            "co": "whois.nic.co",
            "ai": "whois.nic.ai",
            "app": "whois.nic.google",
            "dev": "whois.nic.google",
            "uk": "whois.nic.uk",
            "de": "whois.denic.de",
            "fr": "whois.afnic.fr",
            "nl": "whois.domain-registry.nl",
            "eu": "whois.eu",
            "ru": "whois.tcinet.ru",
            "cn": "whois.cnnic.cn",
            "jp": "whois.jprs.jp",
            "au": "whois.auda.org.au",
            "ca": "whois.cira.ca",
            "br": "whois.registro.br",
            "in": "whois.registry.in",
        }
        whois_server = _WHOIS_SERVERS.get(tld, "whois.iana.org")

        def _raw_whois(host: str, query: str, timeout: int = 10) -> str:
            with _socket.create_connection((host, 43), timeout=timeout) as s:
                s.sendall((query + "\r\n").encode())
                chunks: list[bytes] = []
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
            return b"".join(chunks).decode(errors="replace")

        loop = asyncio.get_event_loop()
        try:
            raw_out = await asyncio.wait_for(
                loop.run_in_executor(None, _raw_whois, whois_server, domain),
                timeout=12,
            )
        except Exception as exc:
            failed = whois_card.failure_card(domain, str(exc))
            await card_transport.send_card(self, chat_id, failed)
            return

        # ── The record as a card ──────────────────────────────────────────────
        fields, servers = whois_card.parse_record(raw_out)
        days = whois_card.days_until(fields["Expires"]) if "Expires" in fields else None
        card = whois_card.whois_card(domain, fields, servers, days=days, raw=raw_out)
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return None
        return await card_transport.send_card(self, chat_id, card)

    async def _handle_docker_cmd(
        self,
        chat_id: int,
        user_id: int,
        text: str = "",
        metadata: Any = None,
    ) -> None:
        """/docker [ps|logs <name>|restart <name>|all|<name>] — smart container dispatch."""
        arg = text[len("/docker") :].strip() if text.lower().startswith("/docker") else text.strip()

        if not arg or arg.lower() in ("ps", "all", "list"):
            cli_cmd = "docker ps"
        elif arg.lower().startswith("logs "):
            name = arg[5:].strip()
            cli_cmd = f"docker logs {name} -n 50"
        elif arg.lower().startswith("restart "):
            name = arg[8:].strip()
            cli_cmd = f"docker restart {name}"
        elif arg.lower().startswith("stop "):
            name = arg[5:].strip()
            cli_cmd = f"docker stop {name}"
        elif arg.lower().startswith("start "):
            name = arg[6:].strip()
            cli_cmd = f"docker start {name}"
        else:
            # Treat bare arg as container name — show its logs
            cli_cmd = f"docker logs {arg} -n 50"

        await self._handle_cli_command(chat_id, user_id, metadata or {}, cli_cmd)

    # -- Host list card -------------------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_hosts_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Rich host list card with per-host inline switch buttons (/hosts)."""
        try:
            from navig.config import get_config_manager

            cfg = get_config_manager()
            host_names = cfg.list_hosts()
            active = cfg.get_active_host() or ""
        except Exception:
            host_names = []
            active = ""

        sep = "\u2501" * 26
        active_label = (
            "  \u2022 " + _tr("tg.cmdx.hosts.active", name=html.escape(active)) if active else ""
        )
        lines: list[str] = [
            f"{sep}\n\U0001f5a5\ufe0f  "
            + _tr("tg.cmdx.hosts.title", count=len(host_names))
            + f"{active_label}\n{sep}",
        ]

        host_data: list[tuple[str, bool]] = []
        for name in host_names:
            try:
                c = cfg.load_host_config(name)
                ip = c.get("host", "")
                user = c.get("user", "")
            except Exception:
                ip, user = "", ""
            is_active = name == active
            icon = "\U0001f7e2" if is_active else "\U0001f535"
            ip_part = f"  <code>{html.escape(ip)}</code>" if ip else ""
            user_part = f"  <i>{html.escape(user)}</i>" if user else ""
            lines.append(f"{icon} <b>{html.escape(name)}</b>{ip_part}{user_part}")
            host_data.append((name, is_active))

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))

        # Per-host switch buttons (2 per row, check-mark for active)
        keyboard: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for name, is_active in host_data:
            label_btn = ("\u2713 " if is_active else "") + name
            row.append({"text": label_btn, "callback_data": f"host_use:{name}"})
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        keyboard.append(
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:hosts"},
                {"text": _tr("tg.cmd.btn.test_active"), "callback_data": "slash:hosttest"},
            ]
        )

        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, "\n".join(lines), keyboard, message_id=message_id
        )

    @rate_limited
    @error_handled
    async def _handle_host_test_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Test connectivity to the active host and show result card."""
        try:
            from navig.config import get_config_manager
            from navig.remote import is_local_host

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
            server_config = cfg.load_server_config(host_name)
            is_local = is_local_host(server_config)
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            host_name, is_local = "localhost", True

        sep = "\u2501" * 26
        header = (
            f"{sep}\n\U0001f4e1  "
            + _tr("tg.cmdx.hosttest.title", host=html.escape(host_name))
            + f"\n{sep}"
        )
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:hosttest"},
                {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
            ]
        ]

        # Send or edit-in-place placeholder
        if message_id is None:
            ack = await self.send_message(
                chat_id,
                f"{header}\n\u23f3 " + _tr("tg.cmdx.hosttest.testing"),
                parse_mode="HTML",
            )
            message_id = (ack or {}).get("message_id")

        try:
            import subprocess
            import sys as _sys

            if is_local:
                result_line = "\U0001f7e2 " + _tr("tg.cmdx.hosttest.local")
            else:
                ip = server_config.get("host", host_name)
                proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                    subprocess.run,
                    [_sys.executable, "-m", "navig", "host", "test", host_name],
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
                if proc.returncode == 0:
                    result_line = "\U0001f7e2 " + _tr(
                        "tg.cmdx.hosttest.ssh_ok", host=html.escape(host_name), ip=html.escape(ip)
                    )
                else:
                    first_err = (
                        out.split("\n")[0][:120] if out else _tr("tg.cmdx.hosttest.conn_failed")
                    )
                    result_line = f"\U0001f534 <b>{html.escape(host_name)}</b> \u2014 {html.escape(first_err)}"
        except Exception as exc:
            result_line = "\U0001f534 " + _tr("tg.cmdx.err", error=html.escape(str(exc)[:100]))

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        body = f"{header}\n{result_line}\n\n<i>\u2500 {now_str} \u2500</i>"
        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, body, keyboard, message_id=message_id
        )

    # -- /use  host switcher --------------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_use_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/use [hostname] — switch active host or show host list with switch buttons."""
        raw = (text or "").strip()
        arg = ""
        for prefix in ("/use ", "/use"):
            if raw.lower().startswith(prefix):
                arg = raw[len(prefix) :].strip()
                break

        try:
            from navig.config import get_config_manager

            cfg = get_config_manager()
        except Exception as exc:
            await self.send_message(
                chat_id, _tr("tg.cmd.config_error", error=html.escape(str(exc))), parse_mode="HTML"
            )
            return

        # ── Switch if arg given ───────────────────────────────────────────────
        if arg:
            import subprocess
            import sys as _sys

            try:
                proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                    subprocess.run,
                    [_sys.executable, "-m", "navig", "host", "use", arg],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode == 0:
                    active = cfg.get_active_host() or arg
                    header = TelegramCommandsMixin._mon_header(
                        "🔀", _tr("tg.cmdx.use.switched_title"), active
                    )
                    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
                    body = (
                        f"{header}\n🟢 "
                        + _tr("tg.cmdx.use.now_using", name=html.escape(active))
                        + f"\n\n<i>─ {now} ─</i>"
                    )
                else:
                    err = (
                        (proc.stdout or proc.stderr or _tr("tg.cmdx.unknown_error"))
                        .strip()
                        .split("\n")[0][:120]
                    )
                    body = (
                        "❌ "
                        + _tr("tg.cmdx.use.could_not", name=html.escape(arg))
                        + f"\n<i>{html.escape(err)}</i>"
                    )
            except Exception as exc:
                body = f"❌ <i>{html.escape(str(exc))}</i>"
            keyboard = [
                [
                    {"text": _tr("tg.cmd.btn.host_list"), "callback_data": "slash:hosts"},
                    {"text": _tr("tg.cmd.btn.test_now"), "callback_data": "slash:hosttest"},
                ]
            ]
            await TelegramCommandsMixin._send_monitor_card(
                self, chat_id, body, keyboard, message_id=message_id
            )
            return

        # ── No arg → show host list with switch buttons ───────────────────────
        await TelegramCommandsMixin._handle_hosts_cmd(
            self, chat_id=chat_id, user_id=user_id, metadata=metadata, message_id=message_id
        )

    # -- /apps + /app  app list / switcher ------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_apps_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/apps — list configured apps with inline switch buttons."""
        try:
            from navig.config import get_config_manager

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
            apps = cfg.list_apps(host_name) if hasattr(cfg, "list_apps") else []
            # NOT get_active_app(host_name): the parameter is `return_source: bool`,
            # so a host name is truthy and the call returns a TUPLE (app, source).
            # `app == active_app` was then never true and the "active" marker on
            # this card had never rendered. Resolution is already host-aware inside.
            active_app = cfg.get_active_app() if hasattr(cfg, "get_active_app") else ""
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            apps, active_app, host_name = [], "", "localhost"

        header = TelegramCommandsMixin._mon_header("📦", _tr("tg.cmdx.apps.title"), host_name)
        now = datetime.now(timezone.utc).strftime("%H:%M UTC")

        if not apps:
            body = (
                f"{header}\n"
                f"⚠️  " + _tr("tg.cmdx.apps.none", host=html.escape(host_name)) + "\n\n"
                f"  " + _tr("tg.cmdx.apps.to_add") + "\n"
                f"  <code>/run navig app add --host {html.escape(host_name)}</code>\n\n"
                f"<i>─ {now} ─</i>"
            )
            keyboard = [
                [
                    {"text": _tr("status.button.refresh"), "callback_data": "slash:apps"},
                    {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
                ]
            ]
            await TelegramCommandsMixin._send_monitor_card(
                self, chat_id, body, keyboard, message_id=message_id
            )
            return

        lines: list[str] = [header]
        for app in apps:
            is_active = app == active_app
            icon = "🟢" if is_active else "🔵"
            suffix = "  " + _tr("tg.cmdx.apps.active_marker") if is_active else ""
            lines.append(f"{icon} <b>{html.escape(app)}</b>{suffix}")

        lines.append(f"\n<i>─ {now} ─</i>")

        # 2-per-row switch buttons
        keyboard: list[list[dict]] = []
        row: list[dict] = []
        for app in apps:
            label = ("✓ " if app == active_app else "") + app
            row.append({"text": label, "callback_data": f"app_use:{app}"})
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        keyboard.append(
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:apps"},
                {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
            ]
        )
        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, "\n".join(lines), keyboard, message_id=message_id
        )

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_app_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/app [name] — switch active app or show app list."""
        raw = (text or "").strip()
        arg = ""
        for prefix in ("/app ", "/app"):
            if raw.lower().startswith(prefix):
                arg = raw[len(prefix) :].strip()
                break

        if arg:
            import subprocess
            import sys as _sys

            try:
                proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                    subprocess.run,
                    [_sys.executable, "-m", "navig", "app", "use", arg],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if proc.returncode == 0:
                    header = TelegramCommandsMixin._mon_header(
                        "📦", _tr("tg.cmdx.apps.switched_title"), arg
                    )
                    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
                    body = (
                        f"{header}\n🟢 "
                        + _tr("tg.cmdx.apps.now_using", name=html.escape(arg))
                        + f"\n\n<i>─ {now} ─</i>"
                    )
                else:
                    err = (
                        (proc.stdout or proc.stderr or _tr("tg.cmdx.unknown_error"))
                        .strip()
                        .split("\n")[0][:120]
                    )
                    body = (
                        "❌ "
                        + _tr("tg.cmdx.use.could_not", name=html.escape(arg))
                        + f"\n<i>{html.escape(err)}</i>"
                    )
            except Exception as exc:
                body = f"❌ <i>{html.escape(str(exc))}</i>"
            keyboard = [
                [
                    {"text": _tr("tg.cmd.btn.app_list"), "callback_data": "slash:apps"},
                    {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
                ]
            ]
            await TelegramCommandsMixin._send_monitor_card(
                self, chat_id, body, keyboard, message_id=message_id
            )
            return

        # No arg → show app list
        await TelegramCommandsMixin._handle_apps_cmd(
            self,
            chat_id=chat_id,
            user_id=user_id,
            metadata=metadata,
            message_id=message_id,
            text=text,
        )

    # -- /files  directory listing --------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_files_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/files [path] — cross-platform directory listing."""
        import pathlib
        import subprocess
        import sys as _sys

        raw = (text or "").strip()
        arg = ""
        for prefix in ("/files ", "/files"):
            if raw.lower().startswith(prefix):
                arg = raw[len(prefix) :].strip()
                break
        target = arg or "~"

        try:
            from navig.config import get_config_manager
            from navig.remote import is_local_host

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
            server_config = cfg.load_server_config(host_name)
            is_local = is_local_host(server_config)
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            host_name, is_local = "localhost", True

        header = TelegramCommandsMixin._mon_header("📁", _tr("tg.cmdx.files.title"), host_name)
        now = datetime.now(timezone.utc).strftime("%H:%M UTC")

        if is_local:
            # ── Local: use pathlib (cross-platform) ─────────────────────────
            resolved = pathlib.Path(target).expanduser().resolve()
            try:
                entries = sorted(resolved.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except PermissionError:
                entries_err = "⛔ " + _tr("tg.cmdx.files.denied", path=html.escape(str(resolved)))
                await TelegramCommandsMixin._send_monitor_card(
                    self,
                    chat_id,
                    f"{header}\n{entries_err}\n\n<i>─ {now} ─</i>",
                    [[{"text": _tr("status.button.home"), "callback_data": "slash:files"}]],
                    message_id=message_id,
                )
                return
            except Exception as exc:
                await TelegramCommandsMixin._send_monitor_card(
                    self,
                    chat_id,
                    f"{header}\n❌ {html.escape(str(exc))}\n\n<i>─ {now} ─</i>",
                    [[{"text": _tr("status.button.home"), "callback_data": "slash:files"}]],
                    message_id=message_id,
                )
                return

            lines: list[str] = [header, f"  📂 <code>{html.escape(str(resolved))}</code>", ""]
            shown = 0
            for entry in entries[:50]:
                if entry.is_dir():
                    icon = "📂"
                elif entry.suffix in (".log", ".txt"):
                    icon = "📄"
                elif entry.suffix in (
                    ".py",
                    ".js",
                    ".ts",
                    ".sh",
                    ".yaml",
                    ".yml",
                    ".json",
                    ".toml",
                ):
                    icon = "🧩"
                elif entry.suffix in (".zip", ".gz", ".tar", ".bz2"):
                    icon = "📦"
                else:
                    icon = "📎"
                try:
                    size = entry.stat().st_size if entry.is_file() else None
                    size_s = (
                        f"  <i>{TelegramCommandsMixin._fmt_size(size)}</i>"
                        if size is not None
                        else ""
                    )
                except Exception:
                    size_s = ""
                lines.append(f"  {icon} {html.escape(entry.name)}{size_s}")
                shown += 1  # noqa: SIM113

            if len(list(resolved.iterdir())) > 50 if resolved.is_dir() else False:
                lines.append("  " + _tr("tg.cmdx.files.and_more"))
            lines.append(f"\n<i>─ {now} ─</i>")
        else:
            # ── Remote: use navig file list ──────────────────────────────────
            try:
                proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                    subprocess.run,
                    [_sys.executable, "-m", "navig", "file", "list", target, "--plain"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                out = (proc.stdout or proc.stderr or "").strip()
            except Exception as exc:
                out = str(exc)
            lines = [
                header,
                f"  📂 <code>{html.escape(target)}</code>",
                "",
                f"<pre>{html.escape(out[:1500])}</pre>",
                f"\n<i>─ {now} ─</i>",
            ]

        parent = str(pathlib.Path(target).expanduser().parent) if is_local else "~"
        keyboard = [
            [
                {"text": _tr("status.button.home"), "callback_data": "slash:files"},
                {"text": _tr("tg.cmd.btn.parent"), "callback_data": f"slash:files:{html.escape(parent)}"},
            ],
            [
                {"text": _tr("status.button.refresh"), "callback_data": f"slash:files:{html.escape(target)}"},
                {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
            ],
        ]
        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, "\n".join(lines), keyboard, message_id=message_id
        )

    # -- /cat  file viewer ----------------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_cat_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/cat <path> — view remote or local file contents."""
        import pathlib
        import subprocess
        import sys as _sys

        raw = (text or "").strip()
        arg = ""
        for prefix in ("/cat ", "/cat"):
            if raw.lower().startswith(prefix):
                arg = raw[len(prefix) :].strip()
                break

        if not arg:
            DIV = "━" * 26
            usage = (
                f"{DIV}\n📄  " + _tr("tg.cmdx.cat.title") + f"\n{DIV}\n\n"
                f"  " + _tr("tg.cmdx.usage_label") + "  <code>/cat &lt;path&gt;</code>\n\n"
                f"  " + _tr("tg.cmdx.examples_label") + "\n"
                f"    <code>/cat /etc/hosts</code>\n"
                f"    <code>/cat ~/.navig/config.yaml</code>\n"
                f"    <code>/cat /var/log/nginx/error.log</code>"
            )
            keyboard = [
                [
                    {"text": _tr("tg.cmd.btn.browse_files"), "callback_data": "slash:files"},
                    {"text": _tr("tg.cmd.btn.close_x"), "callback_data": "slash:close"},
                ]
            ]
            await TelegramCommandsMixin._send_monitor_card(
                self, chat_id, usage, keyboard, message_id=message_id
            )
            return

        try:
            from navig.config import get_config_manager
            from navig.remote import is_local_host

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
            server_config = cfg.load_server_config(host_name)
            is_local = is_local_host(server_config)
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            host_name, is_local = "localhost", True

        header = TelegramCommandsMixin._mon_header("📄", _tr("tg.cmdx.cat.file"), arg)
        now = datetime.now(timezone.utc).strftime("%H:%M UTC")

        if is_local:
            try:
                p = pathlib.Path(arg).expanduser()
                content = p.read_text(encoding="utf-8", errors="replace")
                lines_c = content.splitlines()
                shown = "\n".join(lines_c[:80])
                suffix = (
                    "\n\n" + _tr("tg.cmdx.cat.more_lines", n=len(lines_c) - 80)
                    if len(lines_c) > 80
                    else ""
                )
                body = f"{header}\n<pre>{html.escape(shown)}</pre>{suffix}\n\n<i>─ {now} ─</i>"
            except FileNotFoundError:
                body = (
                    f"{header}\n❌ "
                    + _tr("tg.cmdx.cat.not_found", path=html.escape(arg))
                    + f"\n\n<i>─ {now} ─</i>"
                )
            except Exception as exc:
                body = f"{header}\n❌ {html.escape(str(exc))}\n\n<i>─ {now} ─</i>"
        else:
            try:
                proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                    subprocess.run,
                    [_sys.executable, "-m", "navig", "file", "show", arg, "--plain"],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                out = (proc.stdout or proc.stderr or "").strip()[:3000]
            except Exception as exc:
                out = str(exc)
            body = f"{header}\n<pre>{html.escape(out)}</pre>\n\n<i>─ {now} ─</i>"

        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.browse"), "callback_data": "slash:files"},
                {"text": _tr("status.button.refresh"), "callback_data": f"slash:cat:{html.escape(arg)}"},
            ]
        ]
        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, body, keyboard, message_id=message_id
        )

    # -- /run  remote command runner ------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_run_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/run <command> — execute on active host with nice output card."""
        import subprocess
        import sys as _sys

        raw = (text or "").strip()
        arg = ""
        for prefix in ("/run ", "/run"):
            if raw.lower().startswith(prefix):
                arg = raw[len(prefix) :].strip()
                break

        DIV = "━" * 26
        if not arg:
            usage = (
                f"{DIV}\n⚡  " + _tr("tg.cmdx.run.title") + f"\n{DIV}\n\n"
                f"  " + _tr("tg.cmdx.usage_label") + "  <code>/run &lt;command&gt;</code>\n\n"
                f"  " + _tr("tg.cmdx.examples_label") + "\n"
                f"    <code>/run df -h</code>\n"
                f"    <code>/run systemctl status nginx</code>\n"
                f"    <code>/run ps aux | grep python</code>\n"
                f"    <code>/run tail -n 50 /var/log/syslog</code>\n\n"
                f"  " + _tr("tg.cmdx.run.runs_on")
            )
            keyboard = [
                [
                    {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
                    {"text": _tr("tg.cmd.btn.close_x"), "callback_data": "slash:close"},
                ]
            ]
            await TelegramCommandsMixin._send_monitor_card(
                self, chat_id, usage, keyboard, message_id=message_id
            )
            return

        try:
            from navig.config import get_config_manager

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            host_name = "localhost"

        header = TelegramCommandsMixin._mon_header(
            "⚡", _tr("tg.cmdx.run.run_on", host=host_name), arg[:60]
        )
        now = datetime.now(timezone.utc).strftime("%H:%M UTC")

        # Send placeholder immediately
        if message_id is None:
            ack = await self.send_message(
                chat_id,
                f"{header}\n⏳ " + _tr("tg.cmdx.run.executing"),
                parse_mode="HTML",
            )
            message_id = (ack or {}).get("message_id")

        try:
            proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                subprocess.run,
                [_sys.executable, "-m", "navig", "run", arg, "--plain"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
            rc_icon = "✅" if proc.returncode == 0 else "❌"
            rc_line = f"\n{rc_icon} " + _tr("tg.cmdx.run.exit", code=proc.returncode, time=now)
            out_block = (
                f"<pre>{html.escape(out[:2500])}</pre>" if out else _tr("tg.cmdx.run.no_output")
            )
        except subprocess.TimeoutExpired:
            out_block = "⏱ " + _tr("tg.cmdx.run.timed_out")
            rc_line = f"\n❌ " + _tr("tg.cmdx.run.timeout", time=now)
        except Exception as exc:
            out_block = f"❌ <i>{html.escape(str(exc))}</i>"
            rc_line = f"\n<i>─ {now} ─</i>"

        body = f"{header}\n{out_block}{rc_line}"
        keyboard = [
            [
                {"text": _tr("tg.cmd.btn.rerun"), "callback_data": f"slash:run:{html.escape(arg[:80])}"},
                {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
            ]
        ]
        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, body, keyboard, message_id=message_id
        )

    # -- /backup  status card -------------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_backup_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
        text: str = "",
    ) -> None:
        """/backup — show backup status with inline action buttons."""
        import subprocess
        import sys as _sys

        try:
            from navig.config import get_config_manager

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            host_name = "localhost"

        header = TelegramCommandsMixin._mon_header("💾", _tr("tg.cmdx.backup.title"), host_name)
        now = datetime.now(timezone.utc).strftime("%H:%M UTC")

        try:
            proc = await asyncio.to_thread(  # blocking CLI call — never on the loop
                subprocess.run,
                [_sys.executable, "-m", "navig", "backup", "show", "--plain"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            out = (proc.stdout or proc.stderr or "").strip()
        except Exception as exc:
            out = str(exc)

        if not out or "no configuration exports found" in out.lower() or "no backup" in out.lower():
            body = (
                f"{header}\n\n"
                f"📭  " + _tr("tg.cmdx.backup.none") + "\n\n"
                f"  " + _tr("tg.cmdx.backup.run") + "\n"
                f"    <code>/run navig backup run --all</code>\n\n"
                f"  " + _tr("tg.cmdx.backup.export") + "\n"
                f"    <code>/run navig backup export</code>\n\n"
                f"<i>─ {now} ─</i>"
            )
        else:
            body = f"{header}\n\n<pre>{html.escape(out[:2000])}</pre>\n\n<i>─ {now} ─</i>"

        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:backup"},
                {"text": _tr("tg.cmd.btn.run_backup"), "callback_data": "slash:run:navig backup run --all"},
            ],
            [
                {"text": _tr("tg.cmd.btn.export_config"), "callback_data": "slash:run:navig backup export"},
                {"text": _tr("tg.cmd.btn.hosts"), "callback_data": "slash:hosts"},
            ],
        ]
        await TelegramCommandsMixin._send_monitor_card(
            self, chat_id, body, keyboard, message_id=message_id
        )

    @staticmethod
    def _fmt_size(n: int) -> str:
        """Human-readable file size (bytes → KB/MB/GB)."""
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024:
                return f"{n:.0f} {unit}"
            n /= 1024
        return f"{n:.1f} TB"

    # -- Monitoring helpers ----------------------------------------------------

    @staticmethod
    def _mon_bar(pct: float, width: int = 14) -> str:
        """Unicode progress bar, e.g. ████░░░░░░░░░░ for 28 %."""
        filled = int(round(pct / 100 * width))
        return "█" * filled + "░" * (width - filled)

    @staticmethod
    def _mon_status_icon(pct: float, high: int = 80, med: int = 60) -> str:
        if pct >= high:
            return "🔴"
        if pct >= med:
            return "🟡"
        return "🟢"

    @staticmethod
    def _mon_header(icon: str, title: str, subtitle: str = "") -> str:
        line = "━" * 26
        sub = f"\n<i>{html.escape(subtitle)}</i>" if subtitle else ""
        return f"{line}\n{icon}  <b>{html.escape(title)}</b>{sub}\n{line}"

    @staticmethod
    def _active_host_name(cfg) -> str:
        """The active host, or ``"localhost"`` when none is configured at all.

        Raises :class:`ActiveHostUnverifiable` when a host was named but could not be
        verified — the fallback to this machine is only for "nothing was named".
        """
        host, source = cfg.get_active_host(return_source=True)
        if source == "unresolvable":
            raise ActiveHostUnverifiable(
                "the active host could not be verified right now — refusing to run on this "
                "machine instead. Retry in a moment, or check `navig host list`."
            )
        return host or "localhost"

    @staticmethod
    def _mon_host_ctx() -> tuple:
        """Return (host_name, server_config_dict, is_local)."""
        try:
            from navig.config import get_config_manager
            from navig.remote import is_local_host

            cfg = get_config_manager()
            host_name = TelegramCommandsMixin._active_host_name(cfg)
            server_config = cfg.load_server_config(host_name)
            is_local = is_local_host(server_config)
            return host_name, server_config, is_local
        except ActiveHostUnverifiable:
            raise  # stop with an error, never run on this machine instead
        except Exception:
            return "localhost", {"is_local": True}, True

    async def _send_monitor_card(
        self,
        chat_id: int,
        text_payload: str,
        keyboard: list[list[dict[str, str]]],
        message_id: int | None = None,
        command: str | None = None,
        ai_hint: str | None = None,
        card=None,
    ) -> None:
        """Send monitoring card, editing in-place when message_id is provided.

        On a fresh send (no message_id) honors the per-command AI/Plain style
        when `command` is supplied. In-place refreshes stay plain so the edited
        card content doesn't drift between AI rewrites.

        A handler that measures something structured passes *card*: the bubble
        then carries the meter table and its own buttons, and *text_payload* is
        only the degradation path. A refresh stays rich because the edit goes
        through `card_transport.edit_card`.
        """
        if card is not None:
            if message_id:
                try:
                    from navig.telegram import card_transport

                    if await card_transport.edit_card(self, chat_id, message_id, card):
                        return
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Monitor card rich in-place edit failed: %s", exc)
            send_rich = getattr(self, "send_rich_message", None)
            if send_rich is not None:
                try:
                    sent = await send_rich(
                        chat_id,
                        html=card.rich_html(),
                        fallback_html=text_payload,
                    )
                    # None means it never reached Telegram (no bot session, or rich
                    # messages refused with no fallback body): keep the plain send
                    # below instead of counting a lost card as delivered.
                    if sent is not None:
                        return
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Monitor card rich send failed: %s", exc)
        if message_id:
            try:
                if (
                    await self.edit_message(
                        chat_id,
                        message_id,
                        text_payload,
                        parse_mode="HTML",
                        keyboard=keyboard,
                    )
                    is not None
                ):
                    return
            except Exception as exc:  # noqa: BLE001
                logger.debug("Monitor card in-place edit failed: %s", exc)
        if command:
            await self.send_command_output(
                chat_id,
                text_payload,
                command=command,
                ai_hint=ai_hint,
                parse_mode="HTML",
                keyboard=keyboard,
            )
        else:
            await self.send_message(chat_id, text_payload, parse_mode="HTML", keyboard=keyboard)

    # -- Monitoring command handlers -------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_disk_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Rich disk usage card (/disk /df)."""
        host_name, _server_config, is_local = self._mon_host_ctx()
        lines: list = [self._mon_header("💽", _tr("tg.cmdx.disk.title"), host_name)]
        try:  # the card kit ships with this branch; an older wheel keeps the text
            from navig.telegram import monitor_card as _mc
        except Exception:  # noqa: BLE001
            _mc = None

        # Send ⏳ placeholder immediately on fresh requests; refresh edits in-place
        if message_id is None:
            _ack = await self.send_message(
                chat_id, _tr("tg.cmd.fetching_disk"), parse_mode="HTML"
            )
            message_id = (_ack or {}).get("message_id")

        if is_local:
            meters: list = []
            broken = ""
            try:
                # NEVER psutil.disk_partitions() here: it blocks indefinitely on a
                # cold/disconnected network drive and does not release the GIL —
                # inside the gateway that freezes EVERY endpoint, not just this
                # command. get_disk_info probes drives concurrently under a
                # timeout and serves a cached partition list.
                from navig.commands.monitor import get_disk_info

                shown = 0
                for d in await asyncio.to_thread(get_disk_info, 6):
                    pct = float(d["percent"])
                    icon = self._mon_status_icon(pct)
                    bar = self._mon_bar(pct)
                    measurable = _mc is None or _mc.is_measurable(
                        str(d["mountpoint"]), str(d.get("fstype") or "")
                    )
                    if measurable:
                        # A squashfs snap is 100 % full by construction; counting it
                        # would turn a healthy host red and bury the real volume.
                        meters.append(
                            (str(d["mountpoint"]), pct, float(d["used_gb"]), float(d["total_gb"]))
                        )
                    lines.append(
                        f"\n{icon} <b>{html.escape(str(d['mountpoint']))}</b>  {pct:.0f}%\n"
                        f"<code>{bar}</code>\n"
                        + "  "
                        + _tr(
                            "tg.cmdx.disk.used_total",
                            used=f"{d['used_gb']:.1f}",
                            total=f"{d['total_gb']:.1f}",
                        )
                    )
                    shown += 1
                if not shown:
                    lines.append(_tr("tg.cmdx.disk.none"))
                    broken = _tr("tg.cmdx.disk.none_answered")
            except ImportError:
                lines.append(_tr("tg.cmdx.mon.no_psutil"))
                broken = _tr("tg.cmdx.disk.no_psutil")
            except Exception as exc:
                lines.append(_tr("tg.cmdx.disk.error", error=html.escape(str(exc))))
                broken = _tr("tg.cmdx.disk.unreadable", error=exc)
        else:
            await self._handle_cli_command(
                chat_id, user_id, metadata or {}, "host monitor show --disk"
            )
            return

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:disk"},
                {"text": _tr("tg.cmd.btn.memory"), "callback_data": "slash:memory"},
            ],
            [
                {"text": _tr("tg.cmd.btn.cpu"), "callback_data": "slash:cpu"},
                {"text": _tr("tg.cmd.btn.ports"), "callback_data": "slash:ports"},
            ],
        ]
        fullest = max(meters, key=lambda m: m[1]) if meters else None
        if fullest is not None and fullest[1] >= _mc.RED_PCT:
            verdict = _tr("tg.cmdx.disk.verdict_full", mount=fullest[0], pct=f"{fullest[1]:.0f}")
        elif fullest is not None:
            verdict = _tr(
                "tg.cmdx.disk.verdict_ok_one" if len(meters) == 1 else "tg.cmdx.disk.verdict_ok_many",
                count=len(meters),
            )
        else:
            verdict = broken
        card = None
        if _mc is not None:
            card = _mc.meter_card(
                "💽",
                _tr("tg.cmdx.disk.title"),
                meta=f"{host_name} · {now_str}",
                meters=[
                    _mc.Meter(label, pct, used, total) for label, pct, used, total in meters
                ],
                verdict=verdict,
                footer=_tr("tg.cmdx.disk.footer"),
                buttons=_mc.buttons_from_keyboard(keyboard),
            )
        await self._send_monitor_card(
            chat_id,
            "\n".join(lines),
            keyboard,
            message_id=message_id,
            command="disk",
            ai_hint="Disk usage. Preserve exact percentages and GB figures.",
            card=card,
        )

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_memory_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Rich memory usage card (/memory)."""
        host_name, _server_config, is_local = self._mon_host_ctx()
        lines: list = [self._mon_header("🧠", _tr("tg.cmdx.mem.title"), host_name)]
        try:  # the card kit ships with this branch; an older wheel keeps the text
            from navig.telegram import monitor_card as _mc
        except Exception:  # noqa: BLE001
            _mc = None
        meters: list = []
        broken = ""

        if is_local:
            try:
                import psutil

                vm = psutil.virtual_memory()
                sw = psutil.swap_memory()

                ram_pct = vm.percent
                ram_icon = self._mon_status_icon(ram_pct)
                ram_bar = self._mon_bar(ram_pct)
                ram_used = vm.used / (1024**3)
                ram_total = vm.total / (1024**3)
                ram_avail = vm.available / (1024**3)
                meters.append(
                    (
                        "RAM",
                        ram_pct,
                        ram_used,
                        ram_total,
                        _tr("tg.cmdx.mem.free", value=f"{ram_avail:.1f}"),
                    )
                )

                lines.append(
                    f"\n{ram_icon} <b>RAM</b>  {ram_pct:.0f}%\n"
                    f"<code>{ram_bar}</code>\n"
                    + _tr("tg.cmd.mem_used_total", used=f"{ram_used:.1f}", total=f"{ram_total:.1f}")
                    + "\n"
                    + _tr("tg.cmd.mem_available", value=f"{ram_avail:.1f}")
                )

                if sw.total > 0:
                    sw_pct = sw.percent
                    sw_icon = self._mon_status_icon(sw_pct)
                    sw_bar = self._mon_bar(sw_pct)
                    sw_used = sw.used / (1024**3)
                    sw_total = sw.total / (1024**3)
                    meters.append((_tr("tg.cmdx.mem.swap"), sw_pct, sw_used, sw_total, ""))
                    lines.append(
                        f"\n{sw_icon} <b>" + _tr("tg.cmdx.mem.swap") + f"</b>  {sw_pct:.0f}%\n"
                        f"<code>{sw_bar}</code>\n"
                        + _tr("tg.cmd.mem_used_total", used=f"{sw_used:.1f}", total=f"{sw_total:.1f}")
                    )
                else:
                    lines.append("\n" + _tr("tg.cmd.swap_not_configured"))
            except ImportError:
                lines.append(_tr("tg.cmdx.mon.no_psutil"))
                broken = _tr("tg.cmdx.mem.no_psutil")
            except Exception as exc:
                lines.append(_tr("tg.cmdx.mem.error", error=html.escape(str(exc))))
                broken = _tr("tg.cmdx.mem.unreadable", error=exc)
        else:
            await self._handle_cli_command(chat_id, user_id, metadata or {}, 'run "free -h"')
            return

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:memory"},
                {"text": _tr("tg.cmd.btn.disk"), "callback_data": "slash:disk"},
            ],
            [
                {"text": _tr("tg.cmd.btn.cpu"), "callback_data": "slash:cpu"},
                {"text": _tr("tg.cmd.btn.uptime"), "callback_data": "slash:uptime"},
            ],
        ]
        ram = meters[0] if meters else None
        low_ram = ram is not None and _mc is not None and ram[1] >= _mc.RED_PCT
        if low_ram:
            verdict = _tr("tg.cmdx.mem.verdict_low", pct=f"{ram[1]:.0f}")
        elif ram is not None:
            swap = (
                _tr("tg.cmdx.mem.swap_in_play")
                if len(meters) > 1
                else _tr("tg.cmdx.mem.swap_not_configured")
            )
            verdict = _tr("tg.cmdx.mem.verdict_ok", pct=f"{ram[1]:.0f}", swap=swap)
        else:
            verdict = broken
        card = None
        if _mc is not None:
            card = _mc.meter_card(
                "🧠",
                _tr("tg.cmdx.mem.title"),
                meta=f"{host_name} · {now_str}",
                meters=[
                    _mc.Meter(label, pct, used, total, note=note)
                    for label, pct, used, total, note in meters
                ],
                verdict=verdict,
                footer=_tr("tg.cmdx.mem.footer"),
                buttons=_mc.buttons_from_keyboard(keyboard),
            )
        await self._send_monitor_card(
            chat_id,
            "\n".join(lines),
            keyboard,
            message_id=message_id,
            command="memory",
            ai_hint="RAM and swap status. Preserve exact percentages and GB.",
            card=card,
        )

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_cpu_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Rich CPU & load card (/cpu /top)."""
        host_name, _server_config, is_local = self._mon_host_ctx()
        lines: list = [self._mon_header("⚡", _tr("tg.cmdx.cpu.title"), host_name)]
        try:  # the card kit ships with this branch; an older wheel keeps the text
            from navig.telegram import monitor_card as _mc
        except Exception:  # noqa: BLE001
            _mc = None
        cpu_meter = None
        sheet: list = []
        top_rows: list = []
        broken = ""

        if is_local:
            # Shared collector, off the loop. This card used to sample with
            # `psutil.cpu_percent(interval=0.5)` — a half-second SLEEP on the event
            # loop — and then walk every process. `monitor.get_cpu_info` does the same
            # work from a non-blocking delta sample, and the thread hop keeps the
            # daemon answering while it runs.
            try:
                from navig.commands.monitor import get_cpu_info

                cpu = await asyncio.to_thread(get_cpu_info, 5)
                cpu_pct = float(cpu.get("overall_percent") or 0.0)
                cpu_icon = self._mon_status_icon(cpu_pct)
                cpu_bar = self._mon_bar(cpu_pct)
                physical = cpu.get("physical_cores", 0)
                logical = cpu.get("logical_cores", 0)
                cores_note = _tr("tg.cmdx.cpu.cores_note", physical=physical, logical=logical)
                cpu_meter = (cpu_pct, cores_note)

                lines.append(
                    f"\n{cpu_icon} <b>CPU</b>  {cpu_pct:.0f}%\n"
                    f"<code>{cpu_bar}</code>\n"
                    f"  {cores_note}"
                )

                # Per-core (up to 8)
                per_core = cpu.get("per_core") or []
                if len(per_core) > 1:
                    core_strs = []
                    for i, pct in enumerate(per_core[:8]):
                        c_icon = "🔴" if pct >= 80 else ("🟡" if pct >= 50 else "🟢")
                        core_strs.append(f"[{i}{c_icon}{pct:.0f}%]")
                    sheet.append((_tr("tg.cmdx.cpu.cores"), "  ".join(core_strs)))
                    lines.append("\n" + _tr("tg.cmdx.cpu.cores_line", value="  ".join(core_strs)))

                freq = cpu.get("freq_mhz")
                if freq:
                    freq_max = cpu.get("freq_max_mhz")
                    text = f"{freq:.0f} MHz" + (f" (max {freq_max:.0f} MHz)" if freq_max else "")
                    sheet.append((_tr("tg.cmdx.cpu.frequency"), text))
                    lines.append(
                        "\n"
                        + _tr(
                            "tg.cmdx.cpu.freq_line",
                            value=f"{freq:.0f} MHz"
                            + (f"  (max {freq_max:.0f} MHz)" if freq_max else ""),
                        )
                    )

                load = cpu.get("load_avg")  # None on Windows
                if load:
                    text = f"{load[0]:.2f}  {load[1]:.2f}  {load[2]:.2f} (1m 5m 15m)"
                    sheet.append((_tr("tg.cmdx.cpu.load_average"), f"<code>{text}</code>"))
                    lines.append(
                        "\n"
                        + _tr(
                            "tg.cmdx.cpu.load_line",
                            value=f"{load[0]:.2f}  {load[1]:.2f}  {load[2]:.2f}",
                        )
                    )

                top = cpu.get("top_processes") or []
                if top:
                    lines.append("\n" + _tr("tg.cmdx.cpu.top"))
                    for p in top:
                        pname = html.escape(str(p.get("name") or "?")[:20])
                        ppct = float(p.get("cpu_percent") or 0.0)
                        top_rows.append((str(p.get("pid", "?")), pname, ppct))
                        lines.append(
                            f"  <code>{str(p.get('pid', '?')):>6}  {pname:<20}  {ppct:.1f}%</code>"
                        )

            except ImportError:
                lines.append(_tr("tg.cmdx.mon.no_psutil"))
                broken = _tr("tg.cmdx.cpu.no_psutil")
            except Exception as exc:
                lines.append(_tr("tg.cmdx.cpu.error", error=html.escape(str(exc))))
                broken = _tr("tg.cmdx.cpu.unreadable", error=exc)
        else:
            await self._handle_cli_command(chat_id, user_id, metadata or {}, 'run "uptime"')
            return

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:cpu"},
                {"text": _tr("tg.cmd.btn.memory"), "callback_data": "slash:memory"},
            ],
            [
                {"text": _tr("tg.cmd.btn.disk"), "callback_data": "slash:disk"},
                {"text": _tr("tg.cmd.btn.services"), "callback_data": "slash:services"},
            ],
        ]
        card = None
        if _mc is not None:
            extras: list = []
            if top_rows:
                extras.append(_mc.process_table(top_rows))
            meters = (
                [_mc.Meter("CPU", cpu_meter[0], note=cpu_meter[1])] if cpu_meter is not None else []
            )
            if cpu_meter is not None and cpu_meter[0] >= _mc.RED_PCT:
                verdict = _tr("tg.cmdx.cpu.verdict_busy", pct=f"{cpu_meter[0]:.0f}")
            elif cpu_meter is not None:
                verdict = _tr("tg.cmdx.cpu.verdict_ok", pct=f"{cpu_meter[0]:.0f}")
            else:
                verdict = broken
            card = _mc.meter_card(
                "⚡",
                _tr("tg.cmdx.cpu.title"),
                meta=f"{host_name} · {now_str}",
                meters=meters,
                notes=[*sheet, (_tr("tg.cmdx.cpu.updated"), f"<i>{now_str}</i>")],
                extras=extras,
                verdict=verdict,
                footer=_tr("tg.cmdx.cpu.footer"),
                buttons=_mc.buttons_from_keyboard(keyboard),
            )
        await self._send_monitor_card(
            chat_id,
            "\n".join(lines),
            keyboard,
            message_id=message_id,
            command="cpu",
            ai_hint="CPU load. Preserve exact percentage and load averages.",
            card=card,
        )

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_uptime_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Server uptime card (/uptime)."""
        host_name, _server_config, is_local = self._mon_host_ctx()
        lines: list = [self._mon_header("🕐", _tr("tg.cmdx.uptime.title"), host_name)]

        if is_local:
            try:
                import psutil

                boot_ts = psutil.boot_time()
                boot_dt = datetime.fromtimestamp(boot_ts, tz=timezone.utc)
                now_dt = datetime.now(timezone.utc)
                delta = now_dt - boot_dt

                days = delta.days
                hours, rem = divmod(delta.seconds, 3600)
                minutes, _ = divmod(rem, 60)

                if days > 0:
                    uptime_str = _tr("tg.cmdx.uptime.dhm", d=days, h=hours, m=minutes)
                elif hours > 0:
                    uptime_str = _tr("tg.cmdx.uptime.hm", h=hours, m=minutes)
                else:
                    uptime_str = _tr("tg.cmdx.uptime.m", m=minutes)

                lines.append(
                    "\n🟢 "
                    + _tr("tg.cmdx.uptime.up_for", value=uptime_str)
                    + "\n  "
                    + _tr("tg.cmdx.uptime.since", value=boot_dt.strftime("%Y-%m-%d %H:%M UTC"))
                )

                # Logged-in users
                try:
                    users = psutil.users()
                    if users:
                        lines.append("\n" + _tr("tg.cmdx.uptime.users", n=len(users)))
                        for u in users[:3]:
                            lines.append(
                                f"  {html.escape(u.name)} @ {html.escape(u.terminal or '?')}"
                            )
                except Exception:
                    pass

            except ImportError:
                lines.append(_tr("tg.cmdx.mon.no_psutil"))
            except Exception as exc:
                lines.append(_tr("tg.cmdx.uptime.error", error=html.escape(str(exc))))
        else:
            await self._handle_cli_command(chat_id, user_id, metadata or {}, 'run "uptime -p"')
            return

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:uptime"},
                {"text": _tr("tg.cmd.btn.cpu"), "callback_data": "slash:cpu"},
            ],
            [
                {"text": _tr("tg.cmd.btn.memory"), "callback_data": "slash:memory"},
                {"text": _tr("tg.cmd.btn.disk"), "callback_data": "slash:disk"},
            ],
        ]
        await self._send_monitor_card(
            chat_id,
            "\n".join(lines),
            keyboard,
            message_id=message_id,
            command="uptime",
            ai_hint="Server uptime. Preserve the exact duration value.",
        )

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_services_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Running services card (/services)."""
        host_name, _server_config, is_local = self._mon_host_ctx()
        lines: list = [self._mon_header("⚙️", _tr("tg.cmdx.svc.title"), host_name)]

        if is_local:
            # ONE collector for both platforms — `monitor` already owns the Windows
            # (psutil) and Linux (systemctl) paths, running-first and capped. Run it
            # OFF the loop: win_service_iter walks every service and systemctl shells
            # out, which inline stalled every other request (deck, OS, webhook).
            try:
                from navig.commands.monitor import get_services_info

                info = await asyncio.to_thread(get_services_info, 20)
                svcs = info.get("services") or []
                if not svcs:
                    lines.append("\n" + _tr("tg.cmdx.svc.none"))
                else:
                    total = info.get("count", len(svcs))
                    lines.append("\n🟢 " + _tr("tg.cmdx.svc.count", total=total) + "\n")
                    for svc in svcs:
                        name = str(svc.get("display_name") or svc.get("name") or "")
                        lines.append(f"  • {html.escape(name[:44])}")
            except Exception as exc:
                lines.append(_tr("tg.cmdx.svc.error", error=html.escape(str(exc))))
        else:
            await self._handle_cli_command(
                chat_id,
                user_id,
                metadata or {},
                'run "systemctl list-units --type=service --state=running --no-pager | head -40"',
            )
            return

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:services"},
                {"text": _tr("tg.cmd.btn.ports"), "callback_data": "slash:ports"},
            ],
            [
                {"text": _tr("tg.cmd.btn.cpu"), "callback_data": "slash:cpu"},
                {"text": _tr("tg.cmd.btn.disk"), "callback_data": "slash:disk"},
            ],
        ]
        await self._send_monitor_card(chat_id, "\n".join(lines), keyboard, message_id=message_id)

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_ports_cmd(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Listening ports card (/ports)."""
        host_name, _server_config, is_local = self._mon_host_ctx()
        lines: list = [self._mon_header("🔌", _tr("tg.cmdx.ports.title"), host_name)]

        if is_local:
            # Shared collector, off the loop: net_connections() plus a Process(pid)
            # name lookup per socket is slow enough to stall the daemon inline, and
            # `monitor` already resolves names, marks *-bound addresses and caps the
            # list.
            try:
                from navig.commands.monitor import get_ports_info

                ports = await asyncio.to_thread(get_ports_info, 20)
                if not ports:
                    lines.append("\n" + _tr("tg.cmdx.ports.none"))
                else:
                    lines.append("\n🟢 " + _tr("tg.cmdx.ports.count", total=len(ports)) + "\n")
                    lines.append("<code>PORT      ADDR               PID   PROCESS</code>")
                    lines.append("<code>──────────────────────────────────────────</code>")
                    for p in ports:
                        pname = str(p.get("process_name") or "")[:14]
                        addr_str = str(p.get("address") or "*")
                        pid = p.get("pid") or "?"
                        lines.append(
                            f"<code>{str(p.get('port', '?')):<9} {addr_str:<18} {str(pid):<5}</code>"
                            f" {html.escape(pname)}"
                        )
            except Exception as exc:
                lines.append(_tr("tg.cmdx.ports.error", error=html.escape(str(exc))))
        else:
            await self._handle_cli_command(
                chat_id, user_id, metadata or {}, 'run "ss -tlnp | head -30"'
            )
            return

        now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
        lines.append("\n" + _tr("tg.cmdx.mon.updated", time=now_str))
        keyboard = [
            [
                {"text": _tr("status.button.refresh"), "callback_data": "slash:ports"},
                {"text": _tr("tg.cmd.btn.services"), "callback_data": "slash:services"},
            ],
            [
                {"text": _tr("tg.cmd.btn.cpu"), "callback_data": "slash:cpu"},
                {"text": _tr("tg.cmd.btn.memory"), "callback_data": "slash:memory"},
            ],
        ]
        await self._send_monitor_card(chat_id, "\n".join(lines), keyboard, message_id=message_id)

    # -- Process killer --------------------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_kill_cmd(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        metadata: MessageMetadata | None = None,
        message_id: int | None = None,
    ) -> None:
        """Kill processes by group or name. /kill <group> [--force] [--dry-run].

        Built-in groups: node, python, powershell, pwsh, conhost, esbuild, git,
        windows-terminal, chrome, chrome-tabs, chrome-all-renderers.

        Any other token is treated as a process-name substring match.
        Always shows a confirmation card with candidate count before killing, and the
        rehearsal is the same card family with the Kill button still on it, so an
        operator who dry-runs can carry straight on into the real thing.
        """
        from navig.commands import processes as _proc
        from navig.telegram import card_transport, kill_card

        # Parse args
        args_raw = (
            text[len("/kill") :].strip() if text.lower().startswith("/kill") else text.strip()
        )
        tokens = args_raw.split()
        flags = {t for t in tokens if t.startswith("--")}
        positional = [t for t in tokens if not t.startswith("--")]

        if not positional:
            card = kill_card.usage_card(groups=_proc.list_known_groups())
            await card_transport.send_card(self, chat_id, card)
            return

        target = positional[0].lower()
        force = "--force" in flags
        dry_run = "--dry-run" in flags

        # Enumerate first
        candidates = _proc.find_processes_by_group(target)
        n = len(candidates)

        if n == 0:
            card = kill_card.no_match_card(target)
            await card_transport.send_card(self, chat_id, card)
            return

        # Dry-run: the whole list, the verdict that nothing was killed, and the way on.
        if dry_run:
            card = kill_card.dry_run_card(target, candidates, total=n, force=force)
            if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
                return
            await card_transport.send_card(self, chat_id, card)
            return

        # Self-risky groups carry a warning callout in the confirmation card.
        is_self_risky = target in _proc.SELF_RISKY_GROUPS

        card = kill_card.confirm_card(
            target,
            candidates[:5],
            total=n,
            force=force,
            self_risky=is_self_risky,
        )
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_kill_confirm_callback(
        self, chat_id: int, user_id: int, callback_data: str, message_id: int | None = None
    ) -> None:
        """Callback fired when user taps '🛑 Kill N' on the confirmation card."""
        from navig.commands import processes as _proc

        # Parse callback_data: "kill_confirm:<group>:<mode>"
        parts = callback_data.split(":", 2)
        if len(parts) < 3:
            await self.send_message(chat_id, _tr("tg.cmd.kill_invalid"), parse_mode=None)
            return
        target = parts[1]
        force = parts[2] == "force"

        # Consume the confirmation card BEFORE killing: one tap, one kill. A card left
        # with its button live could be tapped again — or hours later, after the
        # matching processes restarted — and each tap re-ran kill_group with no fresh
        # preview. The in-memory guard covers a double tap that races the edit.
        if message_id:
            consumed = getattr(self, "_kill_cards_consumed", None)
            if consumed is None:
                consumed = set()
                self._kill_cards_consumed = consumed
            if (chat_id, message_id) in consumed:
                return
            consumed.add((chat_id, message_id))
            try:
                await self._api_call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "text": _tr("tg.cmd.killing", target=html.escape(target)),
                        "parse_mode": "HTML",
                        "reply_markup": {"inline_keyboard": []},
                    },
                )
            except Exception:  # noqa: BLE001 — the guard above still blocks a replay
                logger.debug("kill confirm: could not consume the card", exc_info=True)

        report = _proc.kill_group(target, force=force, exclude_self=True, dry_run=False)

        from navig.telegram import card_transport, kill_card

        card = kill_card.result_card(
            target,
            killed=report.get("killed", []),
            skipped=report.get("skipped", []),
            failed=report.get("failed", []),
            force=force,
        )
        # The confirming card becomes the record: one message per kill, and its
        # Kill button is gone with it, so the chat cannot be "confirmed" twice.
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    # -- Briefing / deck -------------------------------------------------------

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_briefing(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        message_id: int | None = None,
    ) -> None:
        """Live infrastructure briefing as a card (/briefing).

        The card is a monitor: a meter for the root disk, a sheet for the daemon,
        the LLM bridge, the vault, the sessions and uptime, the recent commands as
        a list, one verdict sentence, and the actions inside the bubble.  When a
        button opens it, `message_id` is the message that was pressed, so a
        refresh rewrites that message instead of posting a second one.
        """
        from navig.telegram import monitor_card

        now = datetime.now(timezone.utc)
        ts = now.strftime("%H:%M UTC, %d %b %Y")

        try:
            import platform as _pf

            host = _pf.node() or _tr("tg.cmdx.brief.this_machine")
        except Exception:  # noqa: BLE001
            host = _tr("tg.cmdx.brief.this_machine")

        sheet: list[tuple[str, str]] = []

        # Daemon. `systemctl` is Linux/systemd-only — on Windows and macOS it does
        # not exist, so the old code reported "status unavailable" on a healthy
        # install. This briefing is SERVED BY the daemon, so reaching this line
        # means it is running: say that instead of inventing a gap.
        import shutil as _shutil

        daemon_text = ""
        if _shutil.which("systemctl") is not None:
            for scope in ("--user", ""):
                args = ["systemctl"]
                if scope:
                    args.append(scope)
                args += [
                    "show",
                    *monitor_card.DAEMON_UNITS,
                    "--property=Id,ActiveState,ActiveEnterTimestamp",
                ]
                try:
                    proc = await asyncio.wait_for(
                        asyncio.create_subprocess_exec(
                            *args,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        ),
                        timeout=3.0,
                    )
                    stdout, _ = await proc.communicate()
                except Exception:  # noqa: BLE001
                    continue
                found = monitor_card.daemon_fact(monitor_card.parse_units(stdout.decode()))
                if found is not None:
                    _, daemon_text = found
                    break
        if not daemon_text:
            # No unit reported active, yet this process is answering the command:
            # say both things rather than claiming a state we did not observe.
            daemon_text = _tr("tg.cmdx.brief.daemon_running")
        sheet.append(
            (_tr("tg.cmdx.brief.daemon"), f"{monitor_card.check_icon(True)} {daemon_text}")
        )

        try:
            from navig.providers.bridge_grid_reader import get_llm_port

            bridge_port = get_llm_port()
        except Exception:  # noqa: BLE001
            bridge_port = None

        bridge_ok = False
        if bridge_port is not None:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(0.8)
                bridge_ok = sock.connect_ex(("127.0.0.1", int(bridge_port))) == 0
                sock.close()
            except Exception:  # noqa: BLE001
                bridge_ok = False
        sheet.append(
            (_tr("tg.cmdx.brief.bridge"), monitor_card.bridge_fact(bridge_port, bridge_ok))
        )

        try:
            from navig.vault import get_vault

            vault = get_vault()
            key_count = len(vault.list()) if hasattr(vault, "list") else "?"
            sheet.append(
                (_tr("tg.cmdx.brief.vault"), _tr("tg.cmdx.brief.keys", count=key_count))
            )
        except Exception:  # noqa: BLE001
            pass  # best-effort; the briefing stays useful without it

        if _HAS_SESSIONS:
            try:
                sheet.append(
                    (
                        _tr("tg.cmdx.brief.sessions"),
                        _tr("tg.cmdx.brief.active", count=len(get_session_manager().sessions)),
                    )
                )
            except Exception:  # noqa: BLE001
                pass  # best-effort

        uptime = ""
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    "uptime",
                    "-p",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                timeout=_SHORT_CMD_TIMEOUT,
            )
            stdout, _ = await proc.communicate()
            uptime = stdout.decode().strip()
        except Exception:  # noqa: BLE001
            # Fallback for Windows (no `uptime` command)
            try:
                import psutil as _psutil

                booted = datetime.fromtimestamp(_psutil.boot_time(), tz=timezone.utc)
                delta = now - booted
                days, rest = divmod(int(delta.total_seconds()), 86400)
                hours, rest = divmod(rest, 3600)
                uptime = _tr("tg.cmdx.uptime.dhm", d=days, h=hours, m=rest // 60)
            except Exception:  # noqa: BLE001
                uptime = ""
        if uptime:
            sheet.append((_tr("tg.cmdx.brief.uptime"), uptime))

        disk: monitor_card.Meter | None = None
        try:
            proc = await asyncio.wait_for(
                asyncio.create_subprocess_exec(
                    "df",
                    "-h",
                    "/",
                    "--output=used,avail,pcent",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                timeout=_SHORT_CMD_TIMEOUT,
            )
            stdout, _ = await proc.communicate()
            rows = stdout.decode().strip().splitlines()
            if len(rows) >= 2:
                parts = rows[1].split()
                if len(parts) >= 3:
                    pct_text = parts[2].rstrip("%")
                    if pct_text.isdigit():
                        disk = monitor_card.Meter(
                            "/",
                            float(pct_text),
                            note=_tr("tg.cmdx.brief.disk_note", used=parts[0], free=parts[1]),
                        )
        except Exception:  # noqa: BLE001
            # Fallback for Windows (no `df` command)
            try:
                # System drive only, off the loop — the shared collector already
                # knows which drive that is and never enumerates (enumeration is
                # what froze the daemon; see monitor.get_system_disk).
                from navig.commands.monitor import get_system_disk

                rows = await asyncio.to_thread(get_system_disk)
                if rows:
                    row = rows[0]
                    disk = monitor_card.Meter(
                        str(row.get("mount") or "/"),
                        float(row["percent"]),
                        float(row["used_gb"]),
                        float(row["used_gb"]) + float(row["free_gb"]),
                    )
            except Exception:  # noqa: BLE001
                disk = None

        recent: list[str] = []
        trace_file = msg_trace_path()
        if trace_file.exists():
            try:
                with open(trace_file, encoding="utf-8") as handle:
                    for raw in handle.readlines()[-20:]:
                        try:
                            entry = json.loads(raw)
                            role = entry.get("role") or entry.get("type", "")
                            content = str(entry.get("content") or entry.get("text") or "")
                            if role in ("user", "human") and content.startswith("/"):
                                recent.append(f"<code>{html.escape(content[:60])}</code>")
                        except Exception:  # noqa: BLE001
                            pass  # one unparsable trace line must not kill the card
            except Exception:  # noqa: BLE001
                pass  # best-effort

        # The verdict is the one sentence a reader acts on: say what is wrong, or
        # say nothing is. Only a bridge that was CONFIGURED can be missing — an
        # install served entirely by cloud providers has no local bridge to lose.
        problems: list[str] = []
        if bridge_port is not None and not bridge_ok:
            problems.append(_tr("tg.cmdx.brief.problem_bridge", port=bridge_port))
        if disk is not None and disk.pct >= monitor_card.RED_PCT:
            problems.append(_tr("tg.cmdx.brief.problem_disk", pct=f"{disk.pct:.0f}"))
        if problems:
            verdict = _tr("tg.cmdx.brief.needs_attention", problems="; ".join(problems))
        else:
            verdict = _tr("tg.cmdx.brief.all_ok")

        extras = []
        recent_list = monitor_card.bullets(recent[-5:])
        if recent_list is not None:
            extras.append(recent_list)
        else:
            from navig.telegram.card_doc import Para

            extras.append(Para(_tr("tg.cmdx.brief.no_history"), style="italic"))

        card = monitor_card.meter_card(
            "📋",
            _tr("tg.cmdx.brief.title"),
            meta=f"{ts} · {host}",
            meters=[disk] if disk is not None else (),
            notes=sheet,
            extras=extras,
            verdict=verdict,
            footer=_tr("tg.cmdx.brief.footer", host=host),
            buttons=(
                (_tr("status.button.refresh"), "nav:open:briefing"),
                (_tr("tg.cmd.btn.status"), "nav:open:status"),
                (_tr("tg.cmdx.brief.btn_meters"), "nav:cmd:/disk"),
                (_tr("tg.cmd.btn.plans_list"), "nav:cmd:/plans"),
            ),
        )
        rows = card.keyboard()

        from navig.telegram import card_transport, chat_tidy

        # Tagged `system`: the infrastructure briefing is day-bound (group sends
        # are never recorded — chat_tidy only ever covers private chats).
        result: dict | None = None
        with chat_tidy.routine("system"):
            if message_id:
                edited = await card_transport.edit_card(
                    self, chat_id, message_id, card, keyboard=rows
                )
                if edited:
                    # Pinned already, if this channel pins briefings: the message
                    # did not move, so there is nothing to pin again.
                    return
            # One seam for every card: `send_card` owns the rich-first decision, the
            # learned "this server refuses rich" flag, and the classic fallback.
            # One anchored message per chat: a briefing that runs again edits the card it
            # already sent instead of posting a second one (three arrived within 15 minutes
            # on 2026-10-27, at 17:52, 18:01 and 18:07).
            result = await card_transport.publish_card(
                self, chat_id, card, surface="briefing", keyboard=rows
            )

        # Auto-pin briefing in group chats when enabled
        await TelegramCommandsMixin._auto_pin_briefing(self, chat_id, user_id, result)

    async def _auto_pin_briefing(
        self, chat_id: int, user_id: int, send_result: dict | None
    ) -> None:
        """Pin the just-sent briefing message in group chats (best-effort)."""
        await TelegramCommandsMixin._auto_pin_message(
            self,
            chat_id,
            user_id,
            send_result,
            config_key="auto_pin_briefings",
            metadata_key="pinned_briefing_msg_id",
            default_enabled=True,
            label="briefing",
        )

    async def _auto_pin_plans(self, chat_id: int, user_id: int, send_result: dict | None) -> None:
        """Pin the just-sent plans message in group chats (best-effort).

        `telegram.auto_pin_plans` had a COMPLETE Deck toggle -- a switch in
        social-section.tsx, a field in lib/types.ts, an entry in the settings route -- and no
        reader anywhere in the tree. The operator could turn it on, it persisted, and nothing
        was ever pinned. It defaults to False, so wiring it changes nothing until somebody
        opts in.
        """
        await TelegramCommandsMixin._auto_pin_message(
            self,
            chat_id,
            user_id,
            send_result,
            config_key="auto_pin_plans",
            metadata_key="pinned_plans_msg_id",
            default_enabled=False,
            label="plans",
        )

    async def _auto_pin_message(
        self,
        chat_id: int,
        user_id: int,
        send_result: dict | None,
        *,
        config_key: str,
        metadata_key: str,
        default_enabled: bool,
        label: str,
    ) -> None:
        """Pin a just-sent message in a group chat, unpinning the previous one (best-effort).

        Shared by /briefing and /plans. Only three things ever differed between them -- the
        config key, the session-metadata key that tracks what to unpin next time, and the
        default -- so they are parameters rather than a second copy of this method.

        Every step is best-effort on purpose: failing to pin must not turn a message the user
        already received into an error.
        """
        if not send_result or not isinstance(send_result, dict):
            return
        msg_id = send_result.get("message_id")
        if not msg_id:
            return

        try:
            from navig.config import get_config_manager
            from navig.core.coerce import coerce_bool

            tg = get_config_manager().get("telegram") or {}
            # coerce_bool: `navig config set telegram.<key> false` stores the STRING "false"
            # (truthy in Python) -- without this, setting it false never disabled pinning.
            if not coerce_bool(tg.get(config_key, default_enabled), default=default_enabled):
                return
        except Exception:  # noqa: BLE001
            # An unreadable config must not switch an OPT-IN feature on. The briefing key
            # keeps its long-standing fail-open behaviour because its default is True.
            if not default_enabled:
                return

        # Only pin in group / supergroup chats
        try:
            from navig.gateway.channels.telegram import TelegramChannel

            if not TelegramChannel._is_group_chat_id(chat_id):
                return
        except Exception:  # noqa: BLE001
            if chat_id >= 0:
                return  # positive chat_ids are DMs

        # Unpin the previous one if tracked
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            prev_id = sm.get_session_metadata(chat_id, 0, metadata_key, is_group=True)
            if prev_id:
                await self._api_call(
                    "unpinChatMessage", {"chat_id": chat_id, "message_id": prev_id}
                )
        except Exception:  # noqa: BLE001
            pass  # best-effort

        # Pin the new one
        try:
            pin_result = await self._api_call(
                "pinChatMessage",
                {"chat_id": chat_id, "message_id": msg_id, "disable_notification": True},
            )
            if pin_result is not None:
                from navig.gateway.channels.telegram_sessions import get_session_manager

                sm = get_session_manager()
                sm.set_session_metadata(chat_id, 0, metadata_key, msg_id, is_group=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("auto_pin %s failed for chat=%s: %s", label, chat_id, exc)

    async def _handle_pin_cmd(
        self, chat_id: int, user_id: int, metadata: "MessageMetadata"
    ) -> None:
        """/pin — pin the last bot message in this group chat."""
        try:
            from navig.gateway.channels.telegram import TelegramChannel

            is_group = TelegramChannel._is_group_chat_id(chat_id)
        except Exception:  # noqa: BLE001
            is_group = chat_id < 0

        if not is_group:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.pin_group_only"),
                parse_mode="HTML",
            )
            return

        # Find the most recent assistant message_id from session
        try:
            from navig.gateway.channels.telegram_sessions import get_session_manager

            sm = get_session_manager()
            session = sm.get_or_create_session(chat_id, user_id, is_group=True)
            msg_id = None
            for msg in reversed(session.messages):
                if msg.role == "assistant" and msg.message_id:
                    msg_id = msg.message_id
                    break
        except Exception:  # noqa: BLE001
            msg_id = None

        if not msg_id:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.pin_no_message"),
                parse_mode=None,
            )
            return

        pin_result = await self._api_call(
            "pinChatMessage",
            {"chat_id": chat_id, "message_id": msg_id, "disable_notification": True},
        )
        if pin_result is not None:
            await self.send_message(chat_id, _tr("reply.pinned"), parse_mode=None)
        else:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.pin_failed"),
                parse_mode=None,
            )

    async def _handle_deck(self, chat_id: int) -> None:
        """Send a WebApp button to open the Deck (/deck)."""
        deck_url = self._get_deck_url()
        if deck_url:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.deck_opening"),
                parse_mode=None,
                keyboard=[[{"text": _tr("tg.cmd.btn.open_deck"), "web_app": {"url": deck_url}}]],
            )
        else:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.deck_not_configured"),
                parse_mode=None,
            )

    # -- Skills ----------------------------------------------------------------

    @rate_limited
    @error_handled
    async def _handle_skill(
        self,
        chat_id: int,
        user_id: int,
        arg: str,
        metadata: MessageMetadata,
    ) -> None:
        """/skill [list | <id> | <id> <command> [args...]]"""
        parts = arg.split()

        if not parts or parts[0].lower() in ("list", "ls", "help"):
            await self._skill_list(chat_id)
            return

        skill_id = parts[0].lower()
        command = parts[1] if len(parts) > 1 else ""
        extra_args = parts[2:] if len(parts) > 2 else []

        skill_name = skill_id
        try:
            from navig.skills.loader import skills_by_id

            index = skills_by_id()
            if skill_id in index:
                skill_name = index[skill_id].name
            elif not command:
                available = "\n".join(
                    f"  <code>{s.id}</code> - {s.name}"
                    for s in sorted(index.values(), key=lambda x: x.id)[:20]
                )
                await self.send_message(
                    chat_id,
                    _tr(
                        "tg.cmd.skill_not_found",
                        skill=html.escape(skill_id),
                        available=available,
                    ),
                )
                return
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

        tool_args: dict = {
            "skill_id": skill_id,
            "command": command,
            "extra_args": extra_args,
        }
        await self.send_typing(chat_id)

        try:
            from navig.tools.skill_runner import SkillRunTool

            collector: list[str] = []

            async def _on_status(step: str, detail: str, progress: int) -> None:
                collector.append(f"[{progress:3d}%] {step}: {detail}")

            result = await SkillRunTool().run(tool_args, on_status=_on_status)

            if result.success:
                output_text = ""
                if isinstance(result.output, dict):
                    output_text = result.output.get("output") or result.output.get("info") or ""
                else:
                    output_text = str(result.output or "")

                header = f"<b>{html.escape(skill_name)}</b>" + (
                    f" › <code>{html.escape(command)}</code>" if command else ""
                )
                safe_output = html.escape(output_text[:3800])
                msg = (
                    f"{header}\n\n<pre>{safe_output}</pre>"
                    if output_text
                    else f"{header}\n" + _tr("tg.cmdx.skill.done")
                )
                await self.send_message(chat_id, msg)
            else:
                await self.send_message(chat_id, _tr("tg.cmd.skill_error", error=result.error), parse_mode=None)

        except Exception as exc:
            await self.send_message(chat_id, _tr("tg.cmd.skill_crashed", error=exc), parse_mode=None)

    async def _skill_list(self, chat_id: int) -> None:
        """Send a paginated list of all available skills."""
        try:
            from navig.skills.loader import load_all_skills

            skills = load_all_skills()
        except Exception as exc:
            await self.send_message(chat_id, _tr("tg.cmd.skills_load_failed", error=exc), parse_mode=None)
            return

        if not skills:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.no_skills"),
                parse_mode=None,
            )
            return

        by_cat: dict[str, list] = {}
        for skill in sorted(skills, key=lambda s: (s.category, s.id)):
            by_cat.setdefault(skill.category, []).append(skill)

        lines: list[str] = [_tr("tg.cmd.skills_title") + "\n"]
        for cat, cat_skills in sorted(by_cat.items()):
            lines.append(f"\n<b>{cat.title()}</b>")
            for s in cat_skills:
                safety_icon = {"safe": "-", "elevated": "-", "destructive": "-"}.get(s.safety, "-")
                lines.append(f"  {safety_icon} <code>{s.id}</code> - {s.name}")

        lines.append("\n\n" + _tr("tg.cmd.skills_usage"))
        await self.send_message(chat_id, "\n".join(lines))

    # -- CLI command dispatch --------------------------------------------------

    def _match_cli_command(self, text: str) -> str | None:
        """Match a slash command to a navig CLI string.  Returns None if no match."""
        import shlex

        parts = text.strip().split(None, 1)
        if not parts:
            return None
        cmd = parts[0].lower()
        if cmd.startswith("/") and "@" in cmd:
            cmd = cmd.split("@", 1)[0]
        args = parts[1] if len(parts) > 1 else ""

        for entry in _iter_unique_registry():
            if entry.cli_template and f"/{entry.command}" == cmd:
                template = entry.cli_template
                if "{args}" in template:
                    if not args:
                        _no_args = getattr(entry, "no_args_cli", "")
                        if _no_args:
                            return _no_args
                        _da = getattr(entry, "default_args", "")
                        if _da:
                            return template.replace("{args}", shlex.quote(_da))
                        return template.replace(" {args}", "").replace("{args}", "")
                    return template.replace("{args}", shlex.quote(args))
                return template
        return None

    def _build_slash_handlers(
        self,
        chat_id: int,
        user_id: int,
        username: str,
        metadata: Any,
        is_group: bool,
        text: str = "",
    ) -> dict[str, Any]:
        """Build the slash-command dispatch table from _SLASH_REGISTRY.

        Handler entries in the registry map to methods via ``entry.handler``.
        Parameterised commands (/mode, /trace, /restart, /skill) and tier commands
        (/big, /small, /coder, /auto) are handled separately in TelegramChannel and
        are deliberately absent from this dict.
        """
        import inspect

        # ``text`` MUST be here. Handlers take their argument from it (`/lang
        # Russian`, `/trace on`), and a context that omits it hands them an empty
        # string — so a parameterised command would silently act as if it had been
        # sent bare, which for `/lang Russian` means reporting the current value
        # instead of setting it. The live dispatcher in TelegramChannel passes it;
        # this one is currently unwired, and diverging here is how it would come
        # back the day someone wires it. `tests/telegram/test_slash_dispatch_parity.py`
        # pins the parity.
        _ctx = {
            "chat_id": chat_id,
            "user_id": user_id,
            "username": username,
            "metadata": metadata,
            "is_group": is_group,
            "text": text,
        }
        result: dict[str, Any] = {}
        for entry in _SLASH_REGISTRY:
            if not entry.handler:
                continue
            method = getattr(self, entry.handler, None)
            if method is None:
                continue
            try:
                sig = inspect.signature(method)
                kwargs = {k: v for k, v in _ctx.items() if k in sig.parameters}
            except (ValueError, TypeError):
                kwargs = {"chat_id": chat_id}
            cmd_key = f"/{entry.command}"
            result[cmd_key] = lambda m=method, kw=kwargs: m(**kw)
        return result

    @rate_limited
    @error_handled
    @typing_context
    async def _handle_cli_command(
        self,
        chat_id: int,
        user_id: int,
        metadata: MessageMetadata,
        navig_cmd: str,
        message_id: int | None = None,
        explain: bool = False,
    ) -> None:
        """Execute a navig CLI command with typing indicator and send output.

        Failure handling: if on_message() returns output containing a known SSH/
        connection error pattern the response is routed through the auto-heal
        pipeline (AutoHealMixin._heal_failure) instead of being printed raw.

        The answer is one card: the command as the title, the outcome on the
        subtitle (or the exit code as a callout), the output in a monospace block,
        and buttons that re-run or explain it in the same message.
        """
        if self.on_message:
            import time as _time

            _t0 = _time.monotonic()
            try:
                response = await self.on_message(
                    channel="telegram",
                    user_id=str(user_id),
                    message=f"navig {navig_cmd}",
                    metadata=metadata,
                )
            except Exception as _exc:
                # Unexpected exception from the routing layer - treat as UNKNOWN
                response = f"Command exited with code: 255\n{_exc}"
            _duration_ms = int((_time.monotonic() - _t0) * 1000)

            if response:
                # -- Auto-Heal intercept -------------------------------------
                # Import lazily so the autoheal module isn't required at
                # startup; the whole heal pipeline is optional.
                _heal_ctx = None
                try:
                    from navig.gateway.channels.telegram_autoheal import (
                        detect_failure_in_response,
                    )

                    _heal_ctx = detect_failure_in_response(response, navig_cmd)
                except Exception:
                    pass  # never let heal detection crash the normal flow

                if _heal_ctx is not None and hasattr(self, "_heal_failure"):
                    # Fill in the chat/user IDs that the detector can't know
                    _heal_ctx.chat_id = chat_id
                    _heal_ctx.user_id = user_id
                    try:
                        await self._heal_failure(_heal_ctx)
                    except Exception:
                        # Safety net: if the heal pipeline itself crashes,
                        # fall back to showing the raw (but truncated) error.
                        import logging as _log

                        _log.getLogger(__name__).exception(
                            "autoheal: _heal_failure raised unexpectedly"
                        )
                        _raw_fallback = response[:3950]
                        _rendered = (
                            self._md_to_html(_raw_fallback)
                            if hasattr(self, "_md_to_html")
                            else _raw_fallback
                        )
                        await self.send_message(chat_id, _rendered, parse_mode="HTML")
                    return
                # -- Normal path ---------------------------------------------
                if len(response) > 4000:
                    response = response[:3950] + "\n-(truncated)"

                # -- Natural Language Formatting -----------------------------
                # Skip NL for structured list/table commands and for errors —
                # raw formatted output is more useful and twice as fast.
                _LIST_CMDS = (
                    "host list",
                    "app list",
                    "file list",
                    "db list",
                    "db tables",
                    "backup show",
                    "tunnel list",
                    "flow list",
                    "host test",
                    "web vhosts",
                    "plans status",
                )
                _is_list_cmd = any(navig_cmd.strip().startswith(c) for c in _LIST_CMDS)
                _nl_summary = ""
                _is_error = (
                    "Command exited with code" in response
                    or "Missing argument" in response
                    or "Error:" in response
                    or "No such file" in response
                    or "Permission denied" in response
                )
                if explain or (not _is_list_cmd and not _is_error):
                    try:
                        prompt = (
                            f"I just executed the server command '{navig_cmd}' and got this raw output:\n"
                            f"{response}\n\n"
                            "Please summarize this naturally and concisely in 1-2 sentences. "
                            "Talk like a helpful friend. Do not regurgitate the raw output block, just tell me what was achieved or what the status is."
                        )
                        nl_response = await self.on_message(
                            channel="telegram",
                            user_id=str(user_id),
                            message=prompt,
                            metadata=metadata,
                        )
                        if nl_response and not nl_response.startswith("Command exited with code"):
                            # "Explain" keeps the output visible and puts the words above
                            # it; the default path replaces the output with the words.
                            if explain:
                                _nl_summary = nl_response
                            else:
                                response = nl_response
                    except Exception as _nl_err:
                        import logging as _log

                        _log.getLogger(__name__).warning(
                            "NLP formatting failed for cli command: %s", _nl_err
                        )

                if (
                    navig_cmd.strip().startswith("host use")
                    and self._is_cli_command_success(response)
                    and self._has_host_connectivity_confirmation(response)
                ):
                    self._mark_chat_onboarding_step("first-host")

                from navig.gateway.channels.telegram_keyboards import strip_explore_marker

                response = strip_explore_marker(response)
                try:
                    from navig.telegram import card_transport, cli_card

                    _cli = cli_card.card(
                        navig_cmd,
                        response,
                        duration_ms=_duration_ms,
                        summary=_nl_summary,
                        show_explain=not _is_list_cmd,
                    )
                    _rows = _cli.keyboard()
                    if message_id and await card_transport.edit_card(
                        self, chat_id, message_id, _cli, keyboard=_rows
                    ):
                        return
                    _rich_send = getattr(self, "send_rich_message", None)
                    if _rich_send is not None:
                        try:
                            _sent = await _rich_send(
                                chat_id,
                                html=_cli.rich_html(),
                                fallback_html=_cli.classic_html(),
                                keyboard=_rows,
                            )
                            # Only a delivered dict skips the classic floor below.
                            if _sent is not None:
                                return
                        except Exception:  # noqa: BLE001 — the plain send below is the floor
                            pass
                    rendered_response = _cli.classic_html()
                except Exception:  # noqa: BLE001 — a card must never cost the output
                    logger.debug("cli card skipped for %s", navig_cmd, exc_info=True)
                    rendered_response = (
                        self._md_to_html(response) if hasattr(self, "_md_to_html") else response
                    )
                await self.send_message(chat_id, rendered_response, parse_mode="HTML")
            else:
                await self.send_message(chat_id, _tr("tg.cmd.no_output"), parse_mode=None)
        else:
            await self.send_message(chat_id, _tr("tg.cmd.gateway_disconnected"), parse_mode=None)

    # -- Bot registration ------------------------------------------------------

    # Always present in the operator's own conversation, even when the flat list is
    # longer than Telegram's per-scope cap. These answer questions about the chats.
    _OWNER_PRIORITY_COMMANDS: tuple[str, ...] = ("deleted", "sweep", "blocked", "blockcheck")

    def _plugin_menu_entries(self, taken: set[Any]) -> list[dict[str, str]]:
        """Plugin chat commands as menu entries, minus any name already listed."""
        try:
            from navig.telegram import plugin_commands  # noqa: PLC0415
        except ImportError:
            return []
        try:
            return [e for e in plugin_commands.menu_entries() if e["command"] not in taken]
        except Exception as exc:  # noqa: BLE001 — a plugin must never cost the core menu
            logger.warning("plugin commands left out of the bot menu: %s", exc)
            return []

    async def _register_owner_commands(
        self, commands: list[dict[str, str]], head: tuple[str, ...] = ()
    ) -> None:
        """Publish the priority commands in the operator's own DM.

        Telegram caps a command scope at :data:`MAX_BOT_COMMANDS`, so a registry with
        more commands than that silently loses its tail — exactly where the
        own-account surfaces and the plugin commands (*head*) live. A chat scope
        overrides the default for one conversation, so the operator keeps the full list
        with those at its head.
        """
        if len(commands) <= MAX_BOT_COMMANDS:
            return  # the default scope already carries them
        allowed = getattr(self, "allowed_users", None) or []
        if len(allowed) != 1:
            return  # no single owner DM to target
        try:
            owner = int(next(iter(allowed)))
        except (TypeError, ValueError):
            return
        priority = [
            c
            for name in (*TelegramCommandsMixin._OWNER_PRIORITY_COMMANDS, *head)
            for c in commands
            if c.get("command") == name
        ]
        if not priority:
            return
        taken = {c.get("command") for c in priority}
        scoped = (priority + [c for c in commands if c.get("command") not in taken])[:MAX_BOT_COMMANDS]
        result = await self._api_call(
            "setMyCommands",
            {"commands": scoped, "scope": {"type": "chat", "chat_id": owner}},
        )
        if result is not None:
            logger.info("Registered %d bot commands for the owner chat", len(scoped))

    async def _register_commands(self) -> None:
        """Register slash commands with Telegram via setMyCommands API.

        The command list is derived from :data:`_SLASH_REGISTRY` -
        no separate list to keep in sync.
        """
        commands = TelegramCommandsMixin._build_command_list_for_registration()
        # Deck command is opt-in: only added to the bot's command list when
        # telegram.deck_url is configured.  Users without a Deck deployment
        # never see the /deck command in the "/" popup.
        deck_url = self._get_deck_url()
        if deck_url and not any(c.get("command") == "deck" for c in commands):
            commands.append({"command": "deck", "description": "Open the command deck"})
        # Plugin chat commands (``/mail``, ``/vacation``) answer through the plugin seam but
        # are not in the core registry, so without this they never reached the "/" menu.
        plugin_entries = self._plugin_menu_entries({c.get("command") for c in commands})
        commands.extend(plugin_entries)
        # Keep the untruncated list: the owner's chat scope is built from it, because
        # the cap below drops the tail where the own-account surfaces sit.
        all_commands = list(commands)
        if len(commands) > MAX_BOT_COMMANDS:
            keep = [c for c in commands if c.get("command") == "deck"]
            rest = [c for c in commands if c.get("command") != "deck"]
            room = max(0, MAX_BOT_COMMANDS - len(keep))
            dropped = [c.get("command", "") for c in rest[room:]]
            logger.warning(
                "Telegram accepts at most %d bot commands; registering %d and leaving "
                "these out: %s",
                MAX_BOT_COMMANDS,
                room + len(keep),
                ", ".join(dropped),
            )
            commands = rest[:room] + keep
        result = await self._api_call("setMyCommands", {"commands": commands})
        if result is not None:
            logger.info("Registered %d bot commands with Telegram", len(commands))
        else:
            logger.warning("Failed to register bot commands")
        await self._register_owner_commands(
            all_commands, head=tuple(c["command"] for c in plugin_entries)
        )

        # Use the already-resolved deck_url (no second config read). When the deck was
        # deployed by `navig miniapp deploy`, that command owns the menu button (it
        # carries the key AND the v= cache-bust, and re-points on rotation) — setting
        # it again here on every boot would race it with a second writer.
        if deck_url and not self._miniapp_deck_base():
            await self._api_call(
                "setChatMenuButton",
                {
                    "menu_button": {
                        "type": "web_app",
                        "text": _tr("tg.cmd.btn.deck"),
                        "web_app": {"url": deck_url},
                    },
                },
            )
            logger.info("Registered Deck menu button: %s", deck_url)

    def _miniapp_deck_base(self) -> str:
        """``deck.public_url`` when the deck was deployed by ``navig miniapp deploy``."""
        try:
            from navig.config import ConfigManager

            return str(ConfigManager().get("deck.public_url", "") or "").strip()
        except Exception as e:  # noqa: BLE001
            logger.debug("Could not read deck.public_url: %s", e)
            return ""

    def _get_deck_url(self) -> str | None:
        """The URL a Telegram ``web_app`` button should open.

        For a deck deployed with ``navig miniapp deploy`` this is the KEYED entry link
        (``/connect?key=…&v=…``). A bare deck URL carries no key, so the Mini App sends
        no Bearer and the Lighthouse edge answers a bare 401 before the brain ever sees
        a request — "Session expired" on every launch. Falls back to the legacy
        ``telegram.deck_url`` only when no Mini App deck is deployed.
        """
        base = self._miniapp_deck_base()
        if base:
            try:
                from navig.commands.miniapp import _connect_url
                from navig.config import ConfigManager

                sig = str(ConfigManager().get("deck.bundle_sig", "") or "").strip()
                return _connect_url(base, version=sig)
            except Exception as e:  # noqa: BLE001
                logger.debug("Could not build keyed deck URL: %s", e)

        import yaml

        for cfg_path in [
            os.path.join(".navig", "config.yaml"),
            str(global_config_path()),
        ]:
            if os.path.exists(cfg_path):
                try:
                    with open(cfg_path, encoding="utf-8") as f:
                        cfg = yaml.safe_load(f) or {}
                    url = (cfg.get("telegram", {}) or {}).get("deck_url")
                    if url:
                        return url
                except Exception as e:
                    logger.debug("Could not read deck_url from config %s: %s", cfg_path, e)
        return None

    # ── Bot Identity & Auto-Reply Features ─────────────────────────────────

    async def _handle_about(self, chat_id: int) -> None:
        """Learn about NAVIG (/about)."""
        msg = (
            _tr("tg.cmd.about")
        )
        await self.send_message(chat_id, msg, parse_mode="HTML")

    async def _handle_auto_start(self, chat_id: int, user_id: int, text: str) -> None:
        """Turn on auto mode for this chat, optionally with a persona.

        Auto mode is two things: in a group the bot answers every message, not only
        an @mention or a reply; and autonomous continuation (/continue) may run.
        The persona name is checked against the installed personas first -- an
        unknown name used to be stored anyway and reported as "ACTIVATED".
        """
        args = command_args(text).split()
        # No name → keep the current persona (NAVIG unless one was chosen). Switching
        # to it would mark an incidental persona as an explicit choice.
        role = args[0].strip().lower() if args else _active_persona_name(user_id)

        def _unchanged() -> str:
            # A refusal leaves the stored state as it was — say what that state IS.
            # "still off" to someone already in auto mode (changing persona) was false.
            try:
                from navig.store.runtime import get_runtime_store

                prior = get_runtime_store().get_ai_state(user_id) or {}
            except Exception:  # noqa: BLE001 — the wording must not fail the reply
                prior = {}
            if prior.get("mode") == "active":
                who = html.escape(str(prior.get("persona") or "default"))
                return _tr("tg.cmd.auto_unchanged_on", persona=who)
            return _tr("tg.cmd.auto_still_off")

        if args:
            try:
                from navig.personas.resolver import discover_persona_paths

                available = sorted(discover_persona_paths())
            except Exception as exc:  # noqa: BLE001
                logger.warning("persona discovery failed during /auto_start: %s", exc)
                available = []
            if role not in available:
                listing = (
                    ", ".join(f"<code>{html.escape(n)}</code>" for n in available) or _tr("tg.cmd.none_found")
                )
                await self.send_message(
                    chat_id,
                    _tr(
                        "tg.cmd.persona_unknown",
                        persona=html.escape(role),
                        available=listing,
                        state=_unchanged(),
                    ),
                    parse_mode="HTML",
                )
                return

            try:
                from navig.personas.manager import switch_persona

                await switch_persona(
                    name=role,
                    user_id=user_id,
                    chat_id=chat_id,
                    deliver_assets=False,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("persona switch during /auto_start failed: %s", exc)
                await self.send_message(
                    chat_id,
                    _tr(
                        "tg.cmd.persona_switch_failed",
                        persona=html.escape(role),
                        state=_unchanged(),
                    ),
                    parse_mode="HTML",
                )
                return

        try:
            from navig.store.runtime import get_runtime_store

            get_runtime_store().set_ai_state(
                user_id=user_id,
                chat_id=chat_id,
                mode="active",
                persona=role,
                context={"source": "telegram", "command": "auto_start"},
            )
        except Exception as e:
            logger.error("Failed to start auto-reply state: %s", e)
            await self.send_message(chat_id, _tr("tg.cmd.auto_activate_failed"), parse_mode=None)
            return

        await self.send_message(
            chat_id,
            _tr("tg.cmd.auto_activated", persona=html.escape(role)),
            parse_mode="HTML",
        )

    async def _handle_auto_stop(self, chat_id: int, user_id: int) -> None:
        """Stop AI conversational auto-reply."""
        try:
            from navig.store.runtime import get_runtime_store

            get_runtime_store().clear_ai_state(user_id)
            await self.send_message(chat_id, _tr("tg.cmd.auto_deactivated"))
        except Exception as e:
            logger.error("Failed to stop auto-reply state: %s", e)
            await self.send_message(chat_id, _tr("tg.cmd.auto_halted"))

    async def _handle_auto_status(self, chat_id: int, user_id: int) -> None:
        """Check current auto-reply status."""
        state = None
        try:
            from navig.core.continuation import policy_from_context
            from navig.store.runtime import get_runtime_store

            state = get_runtime_store().get_ai_state(user_id)
        except Exception as e:
            logger.error("Failed to read auto-reply state: %s", e)

        if state and state.get("mode") == "active":
            role = state.get("persona") or "default"
            context = state.get("context") or {}
            policy = policy_from_context(context)
            continuation_meta = (
                (context.get("continuation") or {}) if isinstance(context, dict) else {}
            )
            cls_state = continuation_meta.get("last_classifier_state")
            cls_reason = continuation_meta.get("last_classifier_reason")
            busy_until = continuation_meta.get("busy_until")
            busy_reason = continuation_meta.get("busy_reason")
            last_skip_reason = continuation_meta.get("last_skip_reason")
            cont = (
                f"profile={policy.profile}, enabled={policy.enabled}, paused={policy.paused}, "
                f"skip_next={policy.skip_next}, turns={policy.turns_used}/{policy.max_turns}, "
                f"cooldown={policy.cooldown_seconds}s"
            )
            if cls_state:
                cont += f", classifier={cls_state}"
                if cls_reason:
                    cont += f" ({cls_reason})"
            if busy_until:
                cont += f", busy_until={busy_until}"
                if busy_reason:
                    cont += f" ({busy_reason})"
            if last_skip_reason:
                cont += f", last_skip={last_skip_reason}"
            await self.send_message(
                chat_id,
                _tr("tg.cmd.auto_active", role=role, cont=cont),
            )
            return

        await self.send_message(chat_id, _tr("tg.cmd.auto_inactive"))

    async def _handle_continue(self, chat_id: int, user_id: int, text: str = "") -> None:
        """Enable continuation policy with optional profile and space focus.

        Syntax:
          /continue
          /continue <space>
          /continue <profile>
          /continue <profile> <space>
        Profiles: conservative, balanced, aggressive
        """
        try:
            from navig.core.continuation import (
                decision_sensitivity_for_profile,
                merge_policy,
                normalize_profile_name,
                policy_from_context,
                suppression_windows_for_profile,
            )
            from navig.spaces import normalize_space_name
            from navig.store.runtime import get_runtime_store

            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            if state.get("mode") != "active":
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.auto_start_first"),
                    parse_mode="HTML",
                )
                return

            raw_args = command_args(text).split() if text else []
            profile = "conservative"
            preferred_space = ""

            if raw_args:
                head = raw_args[0].strip().lower()
                if head in {"conservative", "balanced", "aggressive"}:
                    profile = normalize_profile_name(head)
                    if len(raw_args) > 1:
                        preferred_space = normalize_space_name(" ".join(raw_args[1:]))
                else:
                    preferred_space = normalize_space_name(" ".join(raw_args))

            context = merge_policy(
                state.get("context") or {},
                profile=profile,
                enabled=True,
                paused=False,
                skip_next=False,
                cooldown_seconds=None,
                max_turns=None,
            )
            if preferred_space:
                context["continuation"] = {
                    **(context.get("continuation") or {}),
                    "space": preferred_space,
                }

            policy = policy_from_context(context)
            windows = suppression_windows_for_profile(policy.profile)
            sensitivity = decision_sensitivity_for_profile(policy.profile)

            store.set_ai_state(
                user_id=user_id,
                chat_id=chat_id,
                mode="active",
                persona=state.get("persona"),  # None keeps the stored persona
                context=context,
            )
            await self.send_message(
                chat_id,
                _tr("tg.cmd.continuation_enabled", profile=profile)
                + _tr(
                    "tg.cmd.continuation_policy",
                    cooldown=policy.cooldown_seconds,
                    max_turns=policy.max_turns,
                    wait=windows.get("wait", 0),
                    blocked=windows.get("blocked", 0),
                    decision=sensitivity,
                )
                + (_tr("tg.cmd.space_focus", space=preferred_space) if preferred_space else ""),
            )
        except Exception as e:
            logger.error("Failed to enable continuation: %s", e)
            await self.send_message(chat_id, _tr("tg.cmd.continuation_enable_failed"))

    async def _handle_pause(self, chat_id: int, user_id: int) -> None:
        """Pause continuation policy without disabling auto mode."""
        try:
            from navig.core.continuation import merge_policy
            from navig.store.runtime import get_runtime_store

            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            context = merge_policy(state.get("context") or {}, paused=True)
            store.set_ai_state(
                user_id=user_id,
                chat_id=chat_id,
                mode=state.get("mode") or "inactive",
                persona=state.get("persona"),  # None keeps the stored persona
                context=context,
            )
            await self.send_message(
                chat_id, _tr("tg.cmd.continuation_paused")
            )
        except Exception as e:
            logger.error("Failed to pause continuation: %s", e)
            await self.send_message(chat_id, _tr("tg.cmd.continuation_pause_failed"))

    async def _handle_skip(self, chat_id: int, user_id: int) -> None:
        """Skip the next continuation trigger."""
        try:
            from navig.core.continuation import merge_policy
            from navig.store.runtime import get_runtime_store

            store = get_runtime_store()
            state = store.get_ai_state(user_id) or {}
            context = merge_policy(state.get("context") or {}, skip_next=True)
            store.set_ai_state(
                user_id=user_id,
                chat_id=chat_id,
                mode=state.get("mode") or "inactive",
                persona=state.get("persona"),  # None keeps the stored persona
                context=context,
            )
            await self.send_message(chat_id, _tr("tg.cmd.continuation_skip"))
        except Exception as e:
            logger.error("Failed to set skip-next continuation: %s", e)
            await self.send_message(chat_id, _tr("tg.cmd.continuation_skip_failed"))

    # ── Persona commands ──────────────────────────────────────────────────────

    async def _handle_persona(self, chat_id: int, user_id: int, text: str = "") -> None:
        """Route /persona subcommands: list, info, reset, or switch."""
        _M = TelegramCommandsMixin
        arg = text[len("/persona") :].strip()
        if not arg or arg == "list":
            await _M._handle_personas(self, chat_id=chat_id, user_id=user_id)
            return
        if arg == "info":
            await _M._handle_persona_info(self, chat_id, user_id)
            return
        if arg == "reset":
            await _M._handle_persona_reset(self, chat_id, user_id)
            return
        # Treat anything else as a persona name to switch to
        await _M._handle_persona_switch(self, chat_id, user_id, arg)

    async def _handle_personas(self, chat_id: int, user_id: int = 0) -> None:
        """List all available personas, showing the currently active one."""
        try:
            from navig.personas.manager import list_personas
            from navig.personas.renderer import render_persona_list
            from navig.personas.store import get_active_persona

            personas = list_personas()
            active_name = get_active_persona(user_id, chat_id)
            text = render_persona_list(personas, active_name)
            await self.send_message(chat_id, text)
        except Exception as e:
            logger.error("_handle_personas error: %s", e)
            # Graceful fallback using builtin list
            try:
                from navig.personas.contracts import BUILTIN_PERSONAS

                roles = "\n".join(f"• <code>{p}</code>" for p in BUILTIN_PERSONAS)
            except Exception:
                roles = "• <code>default</code>\n• <code>assistant</code>\n• <code>tyler</code>\n• <code>storyteller</code>"
            await self.send_message(
                chat_id,
                _tr("tg.cmd.personas_list", roles=roles),
            )

    async def _handle_persona_switch(self, chat_id: int, user_id: int, name: str) -> None:
        """Switch the active AI persona."""
        await self.send_typing(chat_id)
        try:
            from navig.personas.manager import switch_persona
            from navig.personas.renderer import render_switch_confirmation

            config = await switch_persona(
                name=name,
                user_id=user_id,
                chat_id=chat_id,
                deliver_assets=True,
                bot_client=self,
            )
            msg = render_switch_confirmation(config)
            await self.send_message(chat_id, msg)
        except Exception as e:
            logger.error("Failed to switch persona to %r: %s", name, e)
            await self.send_message(
                chat_id,
                _tr(
                    "tg.cmd.persona_switch_error",
                    name=html.escape(name),
                    error=html.escape(str(e)),
                ),
                parse_mode="HTML",
            )

    async def _handle_persona_info(self, chat_id: int, user_id: int) -> None:
        """Show details about the currently active persona."""
        try:
            from navig.personas.manager import get_active_persona_config
            from navig.personas.renderer import render_persona_info

            # get_active_persona_config is sync and returns (config, soul) — not awaitable.
            config, soul_text = get_active_persona_config(user_id, chat_id)
            msg = render_persona_info(config, soul_text)
            await self.send_message(chat_id, msg)
        except Exception as e:
            logger.error("_handle_persona_info error: %s", e)
            await self.send_message(chat_id, _tr("tg.cmd.persona_info_failed"), parse_mode=None)

    async def _handle_persona_reset(self, chat_id: int, user_id: int) -> None:
        """Reset persona to the built-in default."""
        await TelegramCommandsMixin._handle_persona_switch(self, chat_id, user_id, "default")

    async def _handle_explain_ai(self, chat_id: int, user_id: int = 0, text: str = "") -> None:
        topic = command_args(text)
        if not topic:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.explain_usage"),
                parse_mode="HTML",
            )
            return

        await self.send_typing(chat_id)
        try:
            prompt = (
                "Explain the following topic clearly and comprehensively, "
                "structured for a Telegram message:\n\nTopic: " + topic
            )
            # Route through the standard LLM path (same as /think)
            llm_text = ""
            if self.on_message:
                llm_text = await self.on_message(
                    channel="telegram",
                    user_id=str(user_id or chat_id),
                    message=prompt,
                    # `metadata` is a REQUIRED argument of the gateway handler that
                    # `create_telegram_channel()` installs (the telegram worker path);
                    # omitting it raised TypeError on every /explain_ai there.
                    metadata={},
                    # NO `system_override` here, and none should be added back.
                    #
                    # This used to pass metadata={"system_override": "You are an expert
                    # explainer..."}. Nothing has ever read that key — it appeared exactly
                    # ONCE in the whole tree, at this line — so the persona it named never
                    # applied and `/explain_ai` has always answered in the ordinary agent
                    # voice. Removing it changes no behaviour: `channel_router.route()`
                    # does `metadata = metadata or {}` and reads only `user_id`/`group_id`.
                    #
                    # It is removed rather than WIRED on purpose. Honouring a
                    # caller-supplied "replace the system prompt" key would create exactly
                    # the channel the guardrail floor exists to prevent: a per-message way
                    # to substitute an identity for the one that carries the boundaries
                    # (#1119, #1129). The instruction is already carried by `prompt` above,
                    # in the USER turn, where it cannot displace the floor.
                )
            # No second path. A direct `get_llm_router().route(...)` fallback used to
            # sit here; LLMModeRouter has no `route`, so it could only raise
            # AttributeError and print that as "Failed to explain".
            if not str(llm_text or "").strip():
                await self.send_message(
                    chat_id,
                    _tr("tg.cmd.explain_failed"),
                    parse_mode=None,
                )
                return
            from navig.gateway.channels.telegram_keyboards import strip_explore_marker

            await self.send_message(chat_id, strip_explore_marker(str(llm_text)))
        except Exception as e:  # noqa: BLE001
            logger.warning("/explain_ai failed: %s", e)
            await self.send_message(
                chat_id,
                _tr("tg.cmd.explain_failed"),
                parse_mode=None,
            )

    async def _handle_music(self, chat_id: int) -> None:
        await self.send_message(
            chat_id,
            _tr("tg.cmd.music_pending"),
            parse_mode="HTML",
        )

    async def _handle_imagegen(self, chat_id: int, text: str) -> None:
        prompt = text[len("/imagegen") :].strip()
        if not prompt:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.imagegen_usage"),
                parse_mode="HTML",
            )
            return
        await self.send_typing(chat_id)
        await self.send_message(
            chat_id,
            _tr("tg.cmd.imagegen_unavailable"),
            parse_mode=None,
        )

    async def _handle_profile(self, chat_id: int, user_id: int, username: str) -> None:
        await self._handle_user(chat_id, user_id, username)

    async def _handle_quote(self, chat_id: int) -> None:
        await self.send_message(
            chat_id,
            _tr("tg.cmd.quotes_initializing"),
            parse_mode=None,
        )

    async def _handle_respect(self, chat_id: int) -> None:
        await self.send_message(chat_id, _tr("tg.cmd.respect_syncing"), parse_mode=None)

    async def _handle_currency(self, chat_id: int, text: str) -> None:
        await self.send_message(
            chat_id, _tr("tg.cmd.fx_offline"), parse_mode=None
        )

    async def _handle_crypto_list(self, chat_id: int) -> None:
        await self.send_message(
            chat_id,
            _tr("tg.cmd.crypto_ref"),
            parse_mode="HTML",
        )

    @staticmethod
    def _sniff_reminder_intent(text: str) -> str | None:
        """Detect a reminder request in any language; return a ``/remindme …`` string or None.

        Fires on a remind VERB ("remind me", "rappelle-moi", "напомни", …) plus a time
        that `pim.dates.extract_when` can read. The verb is removed and everything else
        is handed to `/remindme` UNCHANGED, so "rappelle-moi lundi prochain à 9h
        d'appeler Sarah" keeps its date — this used to keep only an HH:MM and drop the
        day, turning "lundi prochain" into "today or tomorrow".
        """
        from navig.pim.clock import local_now
        from navig.pim.dates import extract_when
        from navig.telegram.appointments import strip_remind_verb

        rest = strip_remind_verb(text or "")
        if rest is None or extract_when(rest, local_now()) is None:
            return None
        return f"/remindme {rest}"

    def _parse_remindme_request(self, text: str) -> tuple[datetime | None, str, str | None]:
        """Parse a /remindme payload to (remind_at in UTC, message, error).

        One reader for every way a reminder is added — `pim.dates.extract_when`, the
        same grammar `/todo` and the appointment capture use: "in 30 min …",
        "at 18:45 …", "demain 10h …", "lundi 26 octobre 10h30 …", "через 2 дня в 9:00 …",
        in any position.
        """
        from navig.pim.clock import local_now
        from navig.pim.dates import extract_when
        from navig.telegram.todo_actions import _t

        usage = _t("pim.remind.usage") or (
            "Usage: <code>/remindme in 30 min check logs</code> · "
            "<code>/remindme tomorrow 9:00 call mom</code> · "
            "<code>/remindme lundi 26 octobre 10h30 appeler Sarah</code>"
        )
        arg = text[len("/remindme") :].strip()
        if not arg:
            return None, "", usage

        now = local_now()
        found = extract_when(arg, now)
        if found is None:
            unreadable = _t("pim.remind.unreadable") or "I could not find a time in that."
            return None, "", f"{unreadable}\n{usage}"
        when, message = found
        if when <= now:
            past = _t("pim.remind.past") or "That time has already passed."
            return None, "", f"{past}\n{usage}"
        return when.astimezone(timezone.utc), message, None

    async def _handle_remindme(self, chat_id: int, user_id: int, text: str) -> None:
        remind_at, message, err = self._parse_remindme_request(text)
        if err or remind_at is None:
            await self.send_message(chat_id, err or _tr("tg.cmd.reminder_invalid"), parse_mode="HTML")
            return

        from navig.pim.clock import local_now, to_local
        from navig.pim.dates import format_local
        from navig.store.runtime import get_runtime_store
        from navig.telegram.todo_actions import _t

        reminder_id = get_runtime_store().create_reminder(
            user_id=user_id,
            chat_id=chat_id,
            message=message,
            remind_at=remind_at,
        )
        # The operator's clock and language — the same rendering as /reminders.
        when = format_local(to_local(remind_at), local_now())
        safe = html.escape(message)
        body = _t("pim.remind.set", when=when, message=safe, id=reminder_id) or (
            f"⏰ Reminder set — {when}\n{safe}\n<i>#{reminder_id} · /reminders</i>"
        )
        await self.send_message(chat_id, body, parse_mode="HTML")

    async def _handle_myreminders(
        self, chat_id: int, user_id: int, metadata: MessageMetadata | None = None
    ) -> None:
        """Every upcoming ping, grouped by day with its exact time — todo leads and
        one-off `/remindme`s together, each named by its task (`reminders_view`)."""
        from navig.telegram import reminders_view

        text, keyboard = reminders_view.build(user_id)
        # Through send_command_output, so the Deck's AI/Plain toggle (ai_capable) for
        # this command actually does something; plain is a byte-identical send.
        await self.send_command_output(
            chat_id,
            text,
            command="myreminders",
            ai_hint="Upcoming reminders grouped by day; keep every time and task name.",
            parse_mode="HTML",
            keyboard=keyboard["inline_keyboard"],
        )

    async def _handle_cancelreminder(self, chat_id: int, user_id: int, text: str) -> None:
        arg = text[len("/cancelreminder") :].strip()
        if not arg:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.cancelreminder_usage"),
                parse_mode="HTML",
            )
            return

        from navig.store.runtime import get_runtime_store

        store = get_runtime_store()

        if arg.lower() == "all":
            reminders = store.get_user_reminders(user_id) or []
            if not reminders:
                await self.send_message(chat_id, _tr("tg.cmd.no_reminders_to_cancel"), parse_mode=None)
                return
            for r in reminders:
                rid = r.get("id") if isinstance(r, dict) else getattr(r, "id", None)
                if rid is not None:
                    store.cancel_reminder(rid, user_id)
            await self.send_message(
                chat_id,
                _tr(
                    "tg.cmdx.rem.cancelled_one"
                    if len(reminders) == 1
                    else "tg.cmdx.rem.cancelled_many",
                    count=len(reminders),
                ),
                parse_mode=None,
            )
            return

        if not arg.isdigit():
            await self.send_message(
                chat_id,
                _tr("tg.cmd.cancelreminder_usage"),
                parse_mode="HTML",
            )
            return

        reminder_id = int(arg)
        deleted = store.cancel_reminder(reminder_id, user_id)
        if deleted:
            await self.send_message(chat_id, _tr("tg.cmdx.rem.cancelled", id=reminder_id))
        else:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.reminder_not_found", id=reminder_id),
                parse_mode=None,
            )

    async def _handle_extensions(self, chat_id: int, user_id: int = 0, **_: Any) -> None:
        """Switch bot features on and off from the phone (/extensions).

        The switch for every other switch — LOCKED, because if this one could be
        turned off the only route back would be a terminal.
        """
        from navig.telegram import extension_actions

        try:
            body, keyboard = extension_actions.build_list()
        except Exception as exc:  # noqa: BLE001
            logger.warning("/extensions could not read the module registry: %s", exc)
            await self.send_message(chat_id, _tr("tg.cmd.ext_list_failed"))
            return
        # `keyboard=`, not `reply_markup=` — send_message's parameter is `keyboard`
        # and _reply_markup passes an already-built markup dict through unchanged.
        await self.send_message(chat_id, body, parse_mode="HTML", keyboard=keyboard)

    async def _handle_menu(self, chat_id: int, user_id: int = 0, **_: Any) -> None:
        """The hub: one card, then every surface opens in the same message (/menu).

        Before this the bot had no way back. A card's buttons redrew that one card and
        the only route to the tasks was to scroll up to wherever they were last sent —
        so the phone filled with cards and the chat became the navigation.
        """
        from navig.telegram import menu_card

        card, rows = menu_card.home_card(user_id or chat_id)
        sent = None
        send_rich = getattr(self, "send_rich_message", None)
        if send_rich is not None:
            try:
                sent = await send_rich(
                    chat_id,
                    html=card.rich_html(),
                    fallback_html=card.classic_html(),
                    keyboard=rows,
                )
            except Exception as exc:  # noqa: BLE001 — fall through to classic
                logger.debug("/menu rich send failed: %s", exc)
        if not sent:
            await self.send_command_output(
                chat_id,
                card.classic_html(),
                command="menu",
                ai_hint="A menu of the bot's surfaces. Keep the counts and the button labels.",
                parse_mode="HTML",
                keyboard=rows,
            )

    async def _handle_habits(self, chat_id: int, user_id: int = 0, **_: Any) -> None:
        """Habit reminders, with a switch on each one (/habits).

        This used to be a read-only list that ended with "Manage: navig habit list"
        — a screen that shows you a problem and then tells you to go and find a
        terminal. The reminders arrive on this phone; the switch belongs on it too.
        Without one they get muted in Telegram instead, and a muted reminder is
        indistinguishable from a broken one.
        """
        from navig.telegram import habit_actions

        try:
            body, keyboard = habit_actions.build_pause_menu()
        except Exception as exc:  # noqa: BLE001
            logger.warning("/habits could not read the scheduler: %s", exc)
            await self.send_message(chat_id, _tr("tg.cmd.habit_read_failed"))
            return

        if not keyboard.get("inline_keyboard"):
            # The menu's own localized empty state (and its extension banner), plus
            # the next step — a hard-coded English line used to replace both.
            await self.send_message(
                chat_id,
                f"{body}\n\n{habit_actions._t('habit.pause.none_hint')}",
                parse_mode="HTML",
            )
            return

        await self.send_message(chat_id, body, parse_mode="HTML", keyboard=keyboard)

    async def _handle_health(self, chat_id: int, user_id: int) -> None:
        """Where the body stands: weight, trend, sleep, mood — then the habits.

        This used to print habit counts and pending reminders under a
        "Health Space" header, which is scheduler status wearing the word
        health. The numbers it now leads with are the ones the space's own
        CLAUDE.md says this space owns, and the ones its weekly-review prompt
        has been reading from an empty file since April.

        Habit counts stay, below, because they are still true and still useful —
        they are just no longer the whole of what /health means.
        """
        from navig.spaces import body_metrics as bm
        from navig.telegram import body_actions as ba
        from navig.telegram import health_card

        banner = ba.extension_banner()

        try:
            path = bm.resolve_target(chat_id)
            summary = bm.summarize(path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("/health could not read the body record: %s", exc)
            summary = None

        try:
            from navig.scheduler import habit_store

            habit_count: int | None = sum(
                1 for j in habit_store.list_habit_jobs() if j.get("enabled", True)
            )
        except Exception:  # noqa: BLE001
            habit_count = None

        # A card, not column-padded text: the numbers become a sheet (which a phone
        # can read), the sparkline stays preformatted, and the actions sit inside the
        # card instead of in a keyboard that looked unrelated to them.
        classic, rich, keyboard = health_card.build(
            summary,
            habits=habit_count,
            banner=banner,
            unit=ba.t("unit.kg"),
            no_prior=ba.t("week.no_prior"),
            warning=ba._clinician_line(summary.get("trend")) if summary else "",
        )
        sent = False
        if hasattr(self, "send_rich_message"):
            sent = bool(
                await self.send_rich_message(
                    chat_id,
                    html=rich,
                    fallback_html=classic,
                    keyboard=keyboard,
                )
            )
        if not sent:
            await self.send_message(chat_id, classic, parse_mode="HTML", keyboard=keyboard)

    async def _handle_weigh(self, chat_id: int, user_id: int = 0, text: str = "") -> None:
        """Log a weight now — either inline (/weigh 87.4) or by prompting for it."""
        from navig.spaces import body_metrics as bm
        from navig.telegram import body_actions as ba

        arg = (text or "").split(" ", 1)[1].strip() if " " in (text or "") else ""
        path = bm.resolve_target(chat_id)
        day = datetime.now().date().isoformat()

        if not arg:
            await ba.ask_for_weight(self, chat_id, day, path)
            return

        try:
            value = bm.parse_weight(arg)
        except bm.WeightParseError as exc:
            await self.send_message(chat_id, f"⚠️ {html.escape(str(exc))}")
            return
        # The same typo guard as the reply path and the CLI: `/weigh 188` after
        # 88 kg is asked about, not written. Sending it once more confirms.
        try:
            last = bm.latest(path)
            if bm.is_implausible_jump(value, last[1] if last else None):
                if not bm.confirm_value(chat_id, value):
                    delta = abs(value - last[1]) if last else 0.0
                    await self.send_message(
                        chat_id,
                        "⚠️ " + html.escape(
                            ba.t("weigh.implausible", value=f"{value:g}", delta=f"{delta:.1f}")
                        ),
                    )
                    return
        except Exception as exc:  # noqa: BLE001
            logger.warning("/weigh could not check the previous reading: %s", exc)
            await self.send_message(chat_id, _tr("tg.cmd.record_failed"))
            return
        try:
            bm.upsert(path, day, {"weight_kg": f"{value:g}"})
        except Exception as exc:  # noqa: BLE001
            logger.warning("/weigh could not write: %s", exc)
            await self.send_message(chat_id, _tr("tg.cmd.record_failed"))
            return
        # The weight answers the morning's question too. While that prompt still
        # exists its force_reply box keeps re-arming in the client, so it reads as
        # being asked again — clear it and delete the message (rewrite it when it
        # is too old to delete). Best-effort: the weight is already recorded.
        try:
            pending = bm.take_weigh_prompt(chat_id)
            if pending is not None:
                _pday, prompt_id = pending
                if not await ba.dismiss_prompt(self, chat_id, prompt_id):
                    await ba.settle_prompt(
                        self, chat_id, prompt_id, ba.settled_text(path, day, value)
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning("/weigh could not clear the pending prompt: %s", exc)
        # A receipt for something just done — the same as the reply-to-the-prompt
        # path's, which was always tidied; this one stayed forever.
        from navig.telegram import chat_tidy  # noqa: PLC0415

        with chat_tidy.routine("body"):
            await self.send_message(
                chat_id, f"✅ {html.escape(ba.t('weigh.recorded', value=f'{value:g}'))}"
            )

    async def _handle_body(self, chat_id: int, user_id: int = 0) -> None:
        """Send the weekly check-in card on demand."""
        from navig.spaces import body_metrics as bm
        from navig.telegram import body_actions as ba

        path = bm.resolve_target(chat_id)
        day = datetime.now().date().isoformat()
        try:
            text, keyboard = ba.build_weekly_card(path, day)
        except Exception as exc:  # noqa: BLE001
            logger.warning("/body could not build the card: %s", exc)
            await self.send_message(chat_id, _tr("tg.cmd.body_read_failed"))
            return
        result = await self.send_message(chat_id, text, parse_mode="HTML", keyboard=keyboard)
        # The card is answered by taps handled in THIS process, but resolve_target
        # still has to know which metrics.csv it belongs to.
        message_id = ((result or {}).get("result") or {}).get("message_id")
        bm.remember_target(chat_id, path, message_id=message_id, day=day)

    async def _handle_checkins(self, chat_id: int, user_id: int = 0) -> None:
        """Today's check-ins — pills, water and the weigh-in, with their state."""
        from navig.checkins import engine as ci

        try:
            text, markup = ci.list_card(chat_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("/checkins could not build the card: %s", exc)
            await self.send_message(chat_id, _tr("tg.cmd.checkins_read_failed"))
            return
        payload: dict = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if markup:
            payload["reply_markup"] = markup
        await self._api_call("sendMessage", payload)

    async def _handle_poll(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """Post a native Telegram poll: ``/poll Question? | A | B [--multi] [--public] [--quiz=N]``.

        The channel has had ``send_poll`` since before this command existed and nothing ever
        called it. Parsing and the Bot API's own limits live in
        :mod:`navig.telegram.poll_card`; this handler only decides between the card that
        explains the syntax (with the reason when something was refused) and the card that
        records the poll it just posted.
        """
        from navig.telegram import card_transport, poll_card

        parsed = poll_card.parse_poll(text)
        if parsed.error:
            card = poll_card.usage_card(note=parsed.error, buttons=poll_card.default_rows())
            await card_transport.send_card(self, chat_id, card)
            return

        sent = await self.send_poll(
            chat_id,
            parsed.question,
            list(parsed.options),
            is_anonymous=parsed.anonymous,
            poll_type="quiz" if parsed.is_quiz else "regular",
            allows_multiple_answers=parsed.multi,
            correct_option_id=parsed.quiz_index,
        )
        if not sent:
            card = poll_card.usage_card(
                note=_tr("tg.cmdx.poll.refused"),
                buttons=poll_card.default_rows(),
            )
            await card_transport.send_card(self, chat_id, card)
            return

        card = poll_card.created_card(parsed, buttons=poll_card.created_rows())
        await card_transport.send_card(self, chat_id, card)

    async def _handle_cards_index(
        self,
        chat_id: int,
        user_id: int = 0,
        text: str = "",
        message_id: int | None = None,
    ) -> None:
        """The review index: every card family on a page, each one press away.

        Added so the campaign's surfaces can be reviewed without remembering a command per
        surface: every button is ``nav:cmd:<command>``, so the press runs exactly what typing
        the command runs. `‹ Prev` / `Next ›` carry a page number and rewrite the message.
        """
        from navig.telegram import card_transport, review_card

        card = review_card.review_card(review_card.parse_page(text))
        if message_id and await card_transport.edit_card(self, chat_id, message_id, card):
            return
        await card_transport.send_card(self, chat_id, card)

    async def _handle_workout(self, chat_id: int, user_id: int, text: str) -> None:
        """Quick-add a workout reminder.

        /workout           — show next scheduled workout (or prompt to add)
        /workout 08:00     — one-time reminder for today at 08:00
        /workout daily 07:30 — create/update recurring workout habit
        """
        import re as _re
        from datetime import timedelta as _td

        arg = text[len("/workout") :].strip()

        if not arg:
            # Show current workout habit status
            await self._handle_habits(chat_id, user_id)
            return

        # "daily HH:MM" → create/update recurring habit
        daily_match = _re.match(r"^daily\s+(\d{1,2}):(\d{2})$", arg, flags=_re.I)
        if daily_match:
            h, m = int(daily_match.group(1)), int(daily_match.group(2))
            schedule = f"{m} {h} * * 1-5"
            try:
                import base64 as _b64

                from navig.scheduler import habit_store
                from navig.spaces.health import get_habit_template as _ght

                tmpl = _ght("workout")
                b64_msg = _b64.b64encode(tmpl.reminder_message.encode()).decode()
                command = f"NAVIG_HABIT_REMINDER:{chat_id}:{b64_msg}"

                # Live scheduler store — replaces any existing workout habit and
                # starts firing without a daemon restart.
                habit_store.create_job(
                    "habit:workout", schedule, command, timeout_seconds=30, replace=True
                )

                from navig.telegram import card_transport, workout_card  # noqa: PLC0415

                await card_transport.send_card(
                    self,
                    chat_id,
                    workout_card.habit_card(when=f"{h:02d}:{m:02d}"),
                )
            except Exception as exc:
                await self.send_message(
                    chat_id, _tr("tg.cmd.habit_create_failed", error=exc), parse_mode=None
                )
            return

        # "HH:MM" → one-time reminder today (or tomorrow if the time already passed)
        time_match = _re.match(r"^(\d{1,2}):(\d{2})$", arg)
        if time_match:
            h, m = int(time_match.group(1)), int(time_match.group(2))
            if h > 23 or m > 59:
                from navig.telegram import card_transport, workout_card  # noqa: PLC0415

                await card_transport.send_card(
                    self,
                    chat_id,
                    workout_card.usage_card(note="workout.card.bad_time_hint"),
                )
                return
            # Build the time in the server's LOCAL timezone, then store it as UTC. The reminder
            # poller compares remind_at lexicographically against a UTC-canonical now, so a naive
            # local time (the old bug) fired off by the server's UTC offset. Mirrors the correct
            # sibling `_parse_remindme_request`. The zone is LOCAL (DST rules), not a bare
            # `.astimezone()` whose fixed offset kept the old offset across a DST change.
            from navig.pim.clock import local_now

            now_local = local_now()
            remind_local = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
            rolled = remind_local <= now_local
            if rolled:
                remind_local += _td(days=1)
            when_str = remind_local.strftime("%H:%M")  # show the LOCAL time the user entered

            from navig.store.runtime import get_runtime_store

            rid = get_runtime_store().create_reminder(
                user_id=user_id,
                chat_id=chat_id,
                message=_tr("tg.cmdx.workout.message"),
                remind_at=remind_local.astimezone(timezone.utc),
            )
            from navig.telegram import card_transport, workout_card  # noqa: PLC0415

            await card_transport.send_card(
                self,
                chat_id,
                workout_card.reminder_card(when=when_str, rolled=rolled, reminder_id=rid),
            )
            return

        from navig.telegram import card_transport, workout_card  # noqa: PLC0415

        await card_transport.send_card(self, chat_id, workout_card.usage_card())

    async def _handle_stats_global(self, chat_id: int) -> None:
        await self.send_message(chat_id, _tr("tg.cmd.global_stats"))

    async def _handle_choice(self, chat_id: int, text: str) -> None:
        args = text[len("/choice") :].strip()
        if not args:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.choice_usage"),
                parse_mode="HTML",
            )
            return
        import re

        # Normalise separators: | and , become ' or '
        normalised = re.sub(r"\s*[|,]\s*", " or ", args)
        choices = [
            c.strip() for c in re.split(r"\bor\b", normalised, flags=re.IGNORECASE) if c.strip()
        ]
        if len(choices) < 2:
            await self.send_message(
                chat_id,
                _tr("tg.cmd.choice_min"),
                parse_mode="HTML",
            )
            return
        await self.send_message(
            chat_id, _tr("tg.cmd.choice_result", choice=html.escape(random.choice(choices))), parse_mode="HTML"
        )

    async def _handle_kick(self, chat_id: int, text: str) -> None:
        target = text[len("/kick") :].strip()
        await self.send_message(
            chat_id,
            _tr("tg.cmd.restrict_ban", target=html.escape(target)),
            parse_mode="HTML",
        )

    async def _handle_mute(self, chat_id: int, text: str) -> None:
        target = text[len("/mute") :].strip()
        await self.send_message(
            chat_id,
            _tr("tg.cmd.restrict_mute", target=html.escape(target)),
            parse_mode="HTML",
        )

    async def _handle_unmute(self, chat_id: int, text: str) -> None:
        target = text[len("/unmute") :].strip()
        await self.send_message(
            chat_id,
            _tr("tg.cmd.restrict_unmute", target=html.escape(target)),
            parse_mode="HTML",
        )

    async def _handle_search(self, chat_id: int, text: str) -> None:
        query = text[len("/search") :].strip()
        await self.send_message(
            chat_id,
            _tr("tg.cmd.search_offline", query=html.escape(query)),
            parse_mode="HTML",
        )


def _active_persona_name(user_id: int) -> str:
    """The user's current persona ("default" = NAVIG) — never an invented one."""
    from navig.personas.store import get_active_persona

    return get_active_persona(user_id)


async def _feed_reply(type_key: str, title: str, body: str) -> None:
    """Keep a copy of a chat reply in the Feed (NAVIG OS). Never costs the reply."""
    try:
        from navig.notify.publish import plain_text, record_reply  # noqa: PLC0415

        await record_reply(type_key, plain_text(title) or type_key, plain_text(body))
    except Exception:  # noqa: BLE001
        logger.debug("feed reply note failed (%s)", type_key, exc_info=True)
