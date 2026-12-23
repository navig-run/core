"""
Channel Router - Routes messages to appropriate agents

Handles:
- Multi-channel message routing
- Session key resolution
- Agent binding matching
- NAVIG CLI integration
"""

import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from navig.console_helper import strip_ansi
from navig.debug_logger import get_debug_logger
from navig.gateway.session_manager import NavigSessionKey

if TYPE_CHECKING:
    from navig.gateway.server import NavigGateway

logger = get_debug_logger()

#: Appended to a session key for its incognito twin (see ``route_message``).
INCOGNITO_SUFFIX = ":incognito"


def _format_account_rotation_notice(fb: dict[str, Any]) -> str:
    """One plain-text line telling the chat user NAVIG answered on a different
    account/model (a capped Claude Max subscription → a sibling). Plain text (no
    markdown) so it renders under any Telegram parse mode. Reason phrasing is the
    shared canonical one (navig.llm.fallback_policy.describe_category) so chat, the
    CLI, and the deck API all describe a rotation identically."""
    from navig.llm.fallback_policy import describe_category

    to = str(fb.get("to") or "another account").strip()
    why = describe_category(fb.get("reason"))
    if fb.get("kind") == "model":  # a different MODEL answered (fallback policy)
        return f"↻ Primary model was {why} — answered with {to}."
    return f"↻ Primary account was {why} — answered with {to}."


def _stored_persona(metadata: dict[str, Any]) -> str:
    """The operator's persisted persona choice for this chat, or ``""``.

    Best-effort in every direction: a non-numeric user id, a locked runtime store
    or a missing selection all degrade to "no persona", which resolves to the
    shipped identity. Never blocks a reply.
    """
    raw = str(metadata.get("user_id", "") or "").strip()
    if not raw.lstrip("-").isdigit():
        return ""
    try:
        from navig.personas.store import get_active_persona

        return get_active_persona(int(raw)) or ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("stored persona lookup skipped: %s", exc)
        return ""


def _session_space(metadata: dict[str, Any]) -> str:
    """The space whose ``SOUL.md`` this turn should probe: the channel's, else the active one.

    Telegram and the built-in HTTP/WS paths send no ``space`` in their metadata, so
    forwarding ``""`` meant ``navig space switch ops`` never reached
    ``~/.navig/spaces/ops/SOUL.md``. An explicit metadata value still wins; with nothing
    active (or an unreadable store) the space step is skipped, as before.
    """
    explicit = str(metadata.get("space", "") or "").strip()
    if explicit:
        return explicit
    try:
        from navig.commands.space import resolve_active_space

        return resolve_active_space() or ""
    except Exception as exc:  # noqa: BLE001 — never block a reply on the space lookup
        logger.debug("active space unavailable: %s", exc)
        return ""


def _session_working_dir() -> "Path | None":
    """Active space working dir, used for folder-space identity + project personas.

    The daemon never chdirs, so ``Path.cwd()`` would resolve wherever it was launched
    rather than the selected space. ``None`` when unavailable,
    which skips the folder-space step entirely rather than guessing a root.
    """
    try:
        from navig.spaces.active import get_active_working_dir

        return Path(get_active_working_dir())
    except Exception as exc:  # noqa: BLE001
        logger.debug("active working dir unavailable: %s", exc)
        return None


class ChannelRouter:
    """
    Routes messages from channels to agents.

    Resolves:
    - Which agent handles the message
    - What session key to use
    - How to format the response

    Also feeds the proactive engagement tracker with every
    incoming user interaction so the EngagementCoordinator
    can infer operator state and make proactive decisions.
    """

    def __init__(self, gateway: "NavigGateway"):
        self.gateway = gateway
        self.config_manager = gateway.config_manager

        # Cache for agent bindings
        self._bindings_cache: dict | None = None
        self._bindings_cache_time: datetime | None = None

        # Engagement tracker (lazy-loaded)
        self._engagement_tracker = None

    def _get_bindings(self) -> list:
        """Get agent bindings from config (cached)."""
        # Refresh cache every minute
        now = datetime.now()
        if (
            self._bindings_cache is not None
            and self._bindings_cache_time
            and (now - self._bindings_cache_time).total_seconds() < 60
        ):
            return self._bindings_cache

        config = self.config_manager.global_config
        agents_cfg = config.get("agents", {})

        self._bindings_cache = agents_cfg.get("bindings", [])
        self._bindings_cache_time = now

        return self._bindings_cache

    def _resolve_agent(self, channel: str, user_id: str, metadata: dict[str, Any]) -> str:
        """
        Resolve which agent should handle this message.

        Priority:
        1. Specific peer binding
        2. Channel binding
        3. Default agent
        """
        bindings = self._get_bindings()

        # Check for specific peer binding
        for binding in bindings:
            if binding.get("channel") == channel:
                if binding.get("peer") == user_id:
                    return binding.get("agentId", "default")

        # Check for channel binding
        for binding in bindings:
            if binding.get("channel") == channel and not binding.get("peer"):
                return binding.get("agentId", "default")

        # Return default agent
        return self.gateway.config.default_agent

    async def route_message(
        self,
        channel: str,
        user_id: str,
        message: str,
        metadata: dict[str, Any] | None = None,
        *,
        on_partial=None,
        allow_cli: bool = True,
    ) -> str:
        """
        Route a message to the appropriate agent.

        Args:
            channel: Source channel (telegram, discord, etc.)
            user_id: User identifier
            message: Message content
            metadata: Optional additional data (group_id, etc.)
            allow_cli: Whether text starting with ``navig `` may run the CLI as a
                subprocess (and the quick commands that shell out). That path has
                NO approval gate, so it is only safe for a channel whose sender is
                already authenticated as the operator (Telegram's ``allowed_users``,
                the bearer-gated HTTP routes). A channel whose sender identity is
                weaker — an SMS From number, a Slack/Discord member — must pass
                ``False``: the text then goes to the conversational agent, whose
                tools DO go through the approval gate.

        Returns:
            Agent response
        """
        metadata = metadata or {}

        # Record interaction for proactive engagement tracking
        self._record_engagement_interaction(message)

        # Resolve agent
        agent_id = self._resolve_agent(channel, user_id, metadata)

        # Build session key
        if metadata.get("group_id"):
            session_key = NavigSessionKey.for_group(
                agent_id=agent_id, channel=channel, group_id=metadata["group_id"]
            )
        else:
            session_key = NavigSessionKey.for_dm(
                agent_id=agent_id, channel=channel, user_id=user_id
            )

        # Add host context if provided
        if metadata.get("host"):
            session_key = NavigSessionKey.for_host_context(
                base_key=session_key, host_name=metadata["host"]
            )

        # Incognito: a separate, memory-less conversation beside the normal one. Its
        # agent recalls nothing, saves nothing and keeps history in RAM only; leaving
        # incognito (a normal message on the same key) discards it.
        from navig.core.coerce import coerce_bool

        if coerce_bool(metadata.get("incognito"), default=False):
            session_key = f"{session_key}{INCOGNITO_SUFFIX}"
        else:
            self._drop_conv_agent(f"{session_key}{INCOGNITO_SUFFIX}")

        logger.debug(
            "Routing message",
            extra={
                "channel": channel,
                "user_id": user_id,
                "agent_id": agent_id,
                "session_key": session_key,
            },
        )

        # Check for NAVIG command patterns
        response = await self._handle_message(
            agent_id=agent_id,
            session_key=session_key,
            message=message,
            metadata=metadata,
            on_partial=on_partial,
            allow_cli=allow_cli,
        )

        return response

    async def _handle_message(
        self,
        agent_id: str,
        session_key: str,
        message: str,
        metadata: dict[str, Any],
        *,
        on_partial=None,
        allow_cli: bool = True,
    ) -> str:
        """Handle message with NAVIG-aware processing and natural language understanding."""
        msg_lower = message.lower().strip()

        # Check for direct NAVIG commands (ungated subprocess — see route_message)
        if allow_cli and (
            message.strip().startswith("navig ") or message.strip().startswith("/navig ")
        ):
            return await self._execute_navig_command(message, metadata)

        # Check for quick commands
        quick_response = await self._check_quick_commands(message, metadata, allow_cli=allow_cli)
        if quick_response:
            return quick_response

        _yes = ("yes", "go", "proceed", "do it", "ok", "sure", "yep", "yeah")
        _no = ("no", "cancel", "stop", "nevermind", "nope", "nah")
        _pending_task = self._get_conversational_agent(session_key).current_task
        if _pending_task:
            # Decision-model judge (shadow-only): the two tuples below are exact English;
            # Clef reads the same reply in any language. Background, never blocks.
            from navig.agent import judges

            judges.confirm_reply(
                message,
                str(getattr(_pending_task, "goal", "") or _pending_task),
                "confirm" if msg_lower in _yes else "cancel" if msg_lower in _no else "other",
            )

        # Check for confirmation responses
        if msg_lower in _yes:
            agent = self._get_conversational_agent(session_key)
            if agent.current_task:
                return await agent.confirm(True)

        if msg_lower in _no:
            agent = self._get_conversational_agent(session_key)
            if agent.current_task:
                return await agent.confirm(False)

        # Use conversational agent for natural language processing
        agent = self._get_conversational_agent(session_key)

        # Inject user identity from metadata so the LLM knows who it's talking to
        if metadata.get("username") or metadata.get("user_id"):
            agent.set_user_identity(
                user_id=str(metadata.get("user_id", "")),
                username=metadata.get("username", ""),
            )

        # Bind this session's identity: persona (transient from channel metadata,
        # else the operator's stored choice) + active space + working dir. This
        # used to pass the persona NAME only, so a persona's soul.md, tone and
        # banned_phrases never reached the prompt.
        runtime_persona = str(metadata.get("auto_reply_persona", "") or "").strip()
        if not runtime_persona:
            runtime_persona = _stored_persona(metadata)
        if hasattr(agent, "set_active_persona"):
            agent.set_active_persona(
                runtime_persona,
                space=_session_space(metadata),
                cwd=_session_working_dir(),
            )

        detected_language = str(metadata.get("detected_language", "") or "").strip().lower()
        last_detected_language = str(metadata.get("last_detected_language", "") or "")
        last_detected_language = last_detected_language.strip().lower()
        if hasattr(agent, "set_language_preferences"):
            agent.set_language_preferences(
                detected_language=detected_language,
                last_detected_language=last_detected_language,
            )

        # Set up status callback to send updates via WebSocket AND to any
        # per-request status sink a channel registered (e.g. the Telegram deep-path
        # progress / debug renderer). The parameter is annotated non-str/non-empty
        # so the on_status_update setter's string-compat shim does NOT unwrap it —
        # the sink needs the FULL StatusEvent (tool, tokens, cost), not just
        # event.message. The WebSocket path stays string-based as before.
        _status_sink = metadata.get("_status_sink")

        async def send_status(event: object):
            try:
                await self._broadcast_status(session_key, getattr(event, "message", str(event)))
            except Exception as exc:  # noqa: BLE001
                logger.debug("ws status broadcast skipped: %s", exc)
            if _status_sink is not None:
                try:
                    _res = _status_sink(event)
                    if hasattr(_res, "__await__"):
                        await _res
                except Exception as exc:  # noqa: BLE001
                    logger.debug("status sink skipped: %s", exc)

        agent.on_status_update = send_status

        # Extract tier override from metadata (set by Telegram /big /small /coder)
        tier_override = metadata.get("tier_override", "")

        # Forward session tier overrides (from /provider_hybrid) to the
        # agent so the UnifiedRouter can respect per-tier provider/model
        # overrides without touching durable config.
        _sto = metadata.get("session_tier_overrides")
        if _sto:
            agent._session_tier_overrides = _sto  # type: ignore[attr-defined]

        # The operator's own words, when the channel enriched the model-visible
        # message (web context / formatting). The agent stores these in the
        # conversation instead of the enrichment — history rows 18/20 of the
        # 2026-10-22 DM show system instructions replayed as if the user wrote them.
        _raw_user = str(metadata.get("raw_user_message") or "").strip()
        if _raw_user:
            agent._raw_user_message = _raw_user

        # Try conversational processing first
        try:
            # session_key keys the agent's per-conversation tool state (todos): an agent
            # rebuilt after a cache flush must find the same list, not a random new one.
            response = await agent.chat(
                message,
                tier_override=tier_override,
                on_partial=on_partial,
                session_key=session_key,
            )
            if response:
                # Persist the text-detected language back to metadata so the
                # Telegram session store stays in sync and doesn't feed a
                # stale language hint on the next message.
                agent_lang = getattr(agent, "_last_detected_language", "")
                if agent_lang and agent_lang != last_detected_language:
                    metadata["_updated_language"] = agent_lang
                # Surface an account rotation (e.g. a capped Claude Max account →
                # a sibling subscription) at the chat boundary — programmatic
                # agent-to-agent callers (coordinator/delegate) invoke
                # run_agentic directly and never pass through here, so only
                # user-facing chat replies get the notice.
                _acct_fb = getattr(agent, "_last_account_fallback", None)
                if _acct_fb:
                    response = f"{response}\n\n{_format_account_rotation_notice(_acct_fb)}"
                return response
        except Exception as e:
            logger.error("Conversational agent error: %s", e)

        if session_key.endswith(INCOGNITO_SUFFIX):
            # The fallback path has no incognito mode; answering through it could
            # write the very history this chat promised not to keep.
            return "Sorry — I couldn't answer that in this incognito chat. Please try again."

        # Fallback to full AI processing
        return await self.gateway.run_agent_turn(
            agent_id=agent_id,
            session_key=session_key,
            message=message,
        )

    def _get_conversational_agent(self, session_key: str):
        """Get or create conversational agent for session.

        NB: identity is NOT pre-loaded here. A single ``self._soul_content``
        shared by every constructed agent made per-session identity structurally
        impossible — two Telegram users on different personas got the same soul.
        Each agent resolves its own via ``set_active_persona`` (see ``handle``),
        which is cached per ``(persona, space, cwd)`` in the SoulLoader.
        """
        if not hasattr(self, "_conv_agents"):
            self._conv_agents = {}

        if session_key not in self._conv_agents:
            from navig.agent.conv import ConversationalAgent

            # Try to get AI client
            ai_client = None
            try:
                from navig.agent.ai_client import get_ai_client

                ai_client = get_ai_client()
            except Exception:  # noqa: BLE001
                pass  # best-effort; failure is non-critical

            # Durable history MUST be per-session. Omitting `history=` makes
            # ConversationalAgent fall back to ConversationHistory(user_id="default"),
            # so EVERY chat and EVERY user on every channel appended to — and reloaded
            # from — the single shared file <config_dir>/history/default.jsonl. That
            # leaked one user's conversation into another's context and made replies
            # incoherent whenever two people used the bot. The in-memory _conv_agents
            # cache hid it (each session kept its own object), but any cold construction
            # re-read the shared file. session_key is sanitised into a filename by
            # ConversationHistory itself, so "telegram:user:123" → telegram_user_123.jsonl.
            incognito = session_key.endswith(INCOGNITO_SUFFIX)
            history = None
            try:
                from navig.agent.conv.history import ConversationHistory

                history = ConversationHistory(
                    user_id=session_key or "default", persist=not incognito
                )
            except Exception as exc:  # noqa: BLE001
                # Never block a reply on history construction; the agent's own
                # fallback still applies (shared file) but the turn survives.
                logger.warning("Per-session history unavailable for %s: %s", session_key, exc)
                if incognito:
                    # The fallback history PERSISTS; an incognito chat must not.
                    raise

            agent = ConversationalAgent(ai_client=ai_client, history=history)
            if incognito:
                agent.set_incognito(True)
            self._conv_agents[session_key] = agent

        return self._conv_agents[session_key]

    def _drop_conv_agent(self, session_key: str) -> None:
        """Forget one cached conversational agent (no-op when absent)."""
        agents = getattr(self, "_conv_agents", None)
        if agents and agents.pop(session_key, None) is not None:
            logger.debug("Discarded conversational agent %s", session_key)

    def flush_conv_agents(self) -> None:
        """Flush the cached ConversationalAgent instances.

        Call this after a provider/model switch so the next message
        gets a fresh agent that resolves the updated AI client.
        """
        if hasattr(self, "_conv_agents"):
            self._conv_agents.clear()
            logger.debug("ConversationalAgent cache flushed")
            # Tear down any per-chat browser sessions those agents owned so we
            # don't leak Chromium. Idle-GC is the backstop if this is skipped.
            try:
                from navig.agent.tools.browser_session import close_all

                close_all()
            except Exception as exc:  # noqa: BLE001
                logger.debug("browser close_all on flush failed: %s", exc)

    async def warmup(self) -> None:
        """Pre-pay the conversational cold start so the FIRST real message is fast.

        Without this, the first inbound message lazily (a) imports + registers
        ~45 agent tools, (b) initializes the AI client / hybrid router, and
        (c) loads SOUL.md — together ~3–5s the user shouldn't wait through (it's
        why a "tell me a joke" first reply logged ~5s while later ones are
        snappy). We do that work here, once, in a background thread after boot.
        Entirely best-effort: any failure just means the old lazy path runs.
        """
        import asyncio as _asyncio

        def _blocking_warm() -> None:
            try:
                from navig.agent.tools import register_all_tools

                register_all_tools()  # import-bound; the slow part, cached after
            except Exception as exc:  # noqa: BLE001
                logger.debug("warmup: tool registration skipped: %s", exc)
            try:
                # Creates the AI client (hybrid-router singleton) + loads SOUL
                # into the shared cache. The throwaway agent is dropped after.
                agent = self._get_conversational_agent("__warmup__")
                try:
                    agent._agentic_tools_registered = True
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                logger.debug("warmup: agent pre-create skipped: %s", exc)
            finally:
                try:
                    self._conv_agents.pop("__warmup__", None)
                except Exception:  # noqa: BLE001
                    pass
            try:
                # Pre-pay the ~5s plan-context gather (wiki search + disk reads)
                # into the shared process cache, with exactly the defaults the
                # agent's own _get_plan_context_block uses, so the FIRST
                # substantive turn of the first real session reads it instantly
                # instead of blocking before the LLM call. Best-effort.
                from navig.plans.context import PlanContext
                from navig.spaces.resolver import get_default_space

                PlanContext().gather(get_default_space())
            except Exception as exc:  # noqa: BLE001
                logger.debug("warmup: plan-context prime skipped: %s", exc)
            try:
                # Every agent turn lists AI connections to pick an account, which
                # reads the vault. The first vault read in a process derives the
                # machine master key (Argon2id, ~0.35 s plus one-time imports);
                # pay that here, off the reply path, so the first turn after boot
                # is as fast as the rest. It only lists: no OAuth token refresh,
                # no connection writes (vault reads log their usual audit rows).
                from navig.providers.connect import list_connections

                list_connections()
            except Exception as exc:  # noqa: BLE001
                logger.debug("warmup: connection-list prime skipped: %s", exc)

        try:
            # Off the event loop — the imports/inits are blocking and must not
            # stall the gateway run loop or other background tasks.
            await _asyncio.get_running_loop().run_in_executor(None, _blocking_warm)
            logger.debug("Conversational warmup complete — first reply will be fast")
        except Exception as exc:  # noqa: BLE001
            logger.debug("warmup failed (non-fatal): %s", exc)

    def _record_engagement_interaction(self, message: str):
        """Record user interaction for proactive engagement state tracking."""
        try:
            if self._engagement_tracker is None:
                from navig.agent.proactive.engine import get_proactive_engine

                engine = get_proactive_engine()
                self._engagement_tracker = engine

            # Detect message type
            msg_stripped = message.strip()
            if msg_stripped.startswith("navig ") or msg_stripped.startswith("/"):
                msg_type = "command"
                cmd = (
                    msg_stripped.split()[0]
                    if msg_stripped.startswith("navig ")
                    else msg_stripped.split()[0][1:]
                )
            elif "?" in msg_stripped:
                msg_type = "question"
                cmd = None
            else:
                msg_type = "chat"
                cmd = None

            self._engagement_tracker.record_user_message(
                message_type=msg_type,
                command=cmd,
            )
        except Exception:
            pass  # Non-critical — never block message routing

    async def _broadcast_status(self, session_key: str, message: str):
        """Broadcast status update to session.

        Goes through ``ws_broadcast.broadcast_ws`` so per-connection topic
        subscriptions (``{"action": "subscribe", "topic": …}`` on ``/ws``) are
        honored: unsubscribed connections still get everything (backward
        compatible), subscribed ones only get matching topics.
        """
        try:
            from navig.gateway.ws_broadcast import broadcast_ws

            await broadcast_ws(
                self.gateway,
                {
                    "type": "status",
                    "session": session_key,
                    "message": message,
                },
                topic="status",
            )
        except Exception:  # noqa: BLE001
            pass  # best-effort; failure is non-critical

    async def _execute_navig_command(self, message: str, metadata: dict[str, Any]) -> str:
        """Execute a direct NAVIG CLI command."""

        # Extract command
        command = message.strip()
        if command.startswith("/navig "):
            command = command[7:]
        elif command.startswith("navig "):
            command = command[6:]

        logger.info("Executing NAVIG command: %s", command)

        try:
            import asyncio as _asyncio
            import shlex

            proc = await _asyncio.create_subprocess_exec(
                "navig",
                *shlex.split(command),
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.PIPE,
            )
            try:
                stdout_bytes, stderr_bytes = await _asyncio.wait_for(proc.communicate(), timeout=60)
            except _asyncio.TimeoutError:
                proc.kill()
                return "❌ Command timed out (60s limit)"

            output = stdout_bytes.decode(errors="replace")
            if stderr_bytes:
                output += f"\n{stderr_bytes.decode(errors='replace')}"

            if proc.returncode != 0:
                return self._format_command_failure(command, output, proc.returncode)

            return self._format_command_success(command, output)

        except Exception as e:
            return f"❌ Error: {e}"

    @staticmethod
    def _extract_command_suggestions(output: str) -> list[str]:
        suggestions: list[str] = []
        inline_hint = re.search(r"Did you mean", output, flags=re.IGNORECASE)
        if inline_hint:
            tail = output[inline_hint.start() :].splitlines()[0]
            for candidate in re.findall(r"'([^']+)'", tail):
                item = candidate.strip()
                if item:
                    suggestions.append(item)

        for match in re.findall(r"(?m)^\s*navig\s+([^\s].*)$", output):
            candidate = match.strip()
            if candidate:
                suggestions.append(candidate)

        uniq: list[str] = []
        for item in suggestions:
            if item not in uniq:
                uniq.append(item)
        return uniq[:4]

    def _format_command_failure(self, command: str, output: str, exit_code: int) -> str:
        cleaned = strip_ansi(output or "").strip()
        requested = (command.strip().split() or ["command"])[0]

        if "No such command" in cleaned:
            suggestions = self._extract_command_suggestions(cleaned)
            lines = [f"❌ Unknown command: `{requested}`."]
            if suggestions:
                rendered = ", ".join(f"`{item}`" for item in suggestions)
                lines.append(f"Try: {rendered}.")
            lines.append("Use `help` for quick shortcuts or `/help` for Telegram commands.")
            return "\n".join(lines)

        compact_lines = [line.rstrip() for line in cleaned.splitlines() if line.strip()]
        if not compact_lines:
            return f"❌ Command failed (exit {exit_code})."

        preview = compact_lines[:10]
        body = "\n".join(preview)
        suffix = "\n…" if len(compact_lines) > len(preview) else ""
        return f"❌ Command failed (exit {exit_code}).\n{body}{suffix}"

    def _format_command_success(self, command: str, output: str) -> str:
        cleaned = strip_ansi(output or "").strip("\n")
        if not cleaned.strip():
            if command.startswith("auto clipboard"):
                return "📋 Clipboard is empty."
            return "✅ Done. No output returned."

        compact_lines = [line.rstrip() for line in cleaned.splitlines()]
        while compact_lines and not compact_lines[-1].strip():
            compact_lines.pop()

        if command.startswith("auto clipboard"):
            body = "\n".join(compact_lines).strip()
            if not body:
                return "📋 Clipboard is empty."
            if len(body) > 1200:
                body = body[:1170].rstrip() + "\n…(truncated)"
            return f"📋 Clipboard\n{body}"

        max_lines = 24
        preview = compact_lines[:max_lines]
        body = "\n".join(preview)
        if len(compact_lines) > max_lines:
            body += f"\n…({len(compact_lines) - max_lines} more lines)"
        if len(body) > 3400:
            body = body[:3360].rstrip() + "\n…(truncated)"
        return f"✅ Done\n{body}"

    async def _check_quick_commands(
        self, message: str, metadata: dict[str, Any], *, allow_cli: bool = True
    ) -> str | None:
        """Check for quick commands that don't need full AI.

        The ones below the ping check shell out to the CLI (one of them reads the
        operator's clipboard), so a channel without ``allow_cli`` gets only the
        in-process ones.
        """
        msg_lower = message.lower().strip()

        # Status check
        if msg_lower in ("status", "/status"):
            return await self._get_status()

        # Help
        if msg_lower in ("help", "/help"):
            return self._get_help()

        # Ping
        if msg_lower in ("ping", "/ping"):
            return "🏓 Pong! Gateway is running."

        if not allow_cli:
            return None

        # Automation status
        if msg_lower in ("auto", "/auto", "automation", "/automation"):
            return await self._execute_navig_command("navig auto status --plain", metadata)

        # Windows list
        if msg_lower in ("windows", "/windows"):
            return await self._execute_navig_command("navig auto windows --plain", metadata)

        # Clipboard
        if msg_lower in ("clipboard", "/clipboard"):
            return await self._execute_navig_command("navig auto clipboard --plain", metadata)

        # Workflows
        if msg_lower in ("workflows", "/workflows"):
            return await self._execute_navig_command("navig flow list --plain", metadata)

        # Scripts
        if msg_lower in ("scripts", "/scripts"):
            return await self._execute_navig_command("navig script list --plain", metadata)

        return None

    async def _get_status(self) -> str:
        """Get gateway status summary."""
        gateway = self.gateway

        # Session count
        session_count = len(gateway.sessions.sessions)

        # Heartbeat status
        heartbeat_status = "disabled"
        if gateway.heartbeat_runner:
            if gateway.heartbeat_runner.running:
                heartbeat_status = (
                    f"running (next in ~{gateway.heartbeat_runner.get_time_until_next()})"
                )
            else:
                heartbeat_status = "stopped"

        # Cron jobs
        cron_count = 0
        if gateway.cron_service:
            cron_count = len(gateway.cron_service.jobs)

        # Uptime
        uptime = "unknown"
        if gateway.start_time:
            delta = datetime.now() - gateway.start_time
            hours = int(delta.total_seconds() / 3600)
            minutes = int((delta.total_seconds() % 3600) / 60)
            uptime = f"{hours}h {minutes}m"

        return f"""🤖 **NAVIG Gateway Status**

📊 **System**
• Uptime: {uptime}
• Active sessions: {session_count}

💓 **Heartbeat**
• Status: {heartbeat_status}

📅 **Cron Jobs**
• Scheduled: {cron_count}

🔌 **Channels**
• Configured: {len(gateway.channels)}
"""

    def _get_help(self) -> str:
        """Get help message."""
        return """🤖 **Hey! I'm NAVIG, your friendly AI assistant!**

**💬 Just Talk to Me:**
I understand natural language! Just tell me what you want:
• "Open calculator and type 2+2"
• "Snap VS Code to the left"
• "Show me all open windows"
• "Create a workflow to backup my files"

I'll plan and execute tasks automatically! 🚀

**Quick Commands:**
• `status` - Gateway status
• `ping` - Check if alive
• `help` - This message
• `auto` - Automation status
• `windows` - List open windows
• `clipboard` - Get clipboard content
• `workflows` - List automation workflows
• `scripts` - List Python scripts

**Desktop Automation:**
• "Open [app name]" - Launch applications
• "Click at 100, 200" - Click coordinates
• "Type hello world" - Type text
• "Snap [app] to the left/right" - Arrange windows
• "Show clipboard" - Get clipboard content

**AI Evolution:**
• "Create a workflow to [task]" - Generate automation
• "Make a script that [does something]" - Generate Python

**Confirmation:**
When I show you a plan, just reply:
• `yes` / `go` - Proceed with the plan
• `no` / `cancel` - Cancel the task

**DevOps (via navig commands):**
• `navig host list` - List hosts
• `navig run <cmd>` - Run remote command

I'm here to help - just ask! 😊
"""
