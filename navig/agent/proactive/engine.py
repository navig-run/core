"""
Proactive Assistance Engine

Orchestrates proactive checks (calendar, email, monitoring) and
proposes actions based on context.

Inspired by proactive assistance loop patterns.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from navig import console_helper as ch
from navig.agent.proactive.providers import (
    CalendarProvider,
    EmailProvider,
    MockCalendar,
    MockEmail,
)
from navig.core.hooks import HookEvent, register_hook, trigger_hook, unregister_hook

# -- Watchers -----------------------------------------------------------------
# A capability that owns its own notion of "due" (the Calendar plugin's imported agenda)
# registers ONE async tick here instead of starting a loop of its own. The engine stays the
# single execution owner: one loop, one cadence, one place to switch it all off.
#
# ``has_work`` answers "is there anything to watch?" without doing the work -- it is what
# lets the engine start for a locally imported calendar with no Google and no mailbox.
_WATCHERS: dict[str, tuple[Callable[[], Awaitable[Any]], Callable[[], bool] | None]] = {}


def register_watcher(
    name: str,
    tick: Callable[[], Awaitable[Any]],
    *,
    has_work: Callable[[], bool] | None = None,
) -> None:
    """Run ``tick()`` on every engine cycle. Re-registering a name replaces it."""
    if not name or not callable(tick):
        raise ValueError("a watcher needs a name and an async tick")
    _WATCHERS[name] = (tick, has_work)


def unregister_watcher(name: str) -> None:
    _WATCHERS.pop(name, None)


def watchers() -> list[str]:
    return sorted(_WATCHERS)


def _watchers_with_work() -> bool:
    for _tick, has_work in list(_WATCHERS.values()):
        try:
            if has_work is None or has_work():
                return True
        except Exception:  # noqa: BLE001 -- an unreadable source is "no work", never a crash
            logging.getLogger(__name__).debug("watcher has_work failed", exc_info=True)
    return False


def _proactive_enabled() -> bool:
    """``proactive.enabled`` read LIVE, so switching it off stops deliveries within a cycle
    (it was only read at boot, which made "off" mean "off after the next restart")."""
    try:
        from navig.config import get_config_manager  # noqa: PLC0415
        from navig.core.coerce import coerce_bool  # noqa: PLC0415

        return coerce_bool(get_config_manager().get("proactive.enabled"), default=True)
    except Exception:  # noqa: BLE001 -- config unreadable: keep the default (on)
        return True


def _t(key: str, fallback: str, **fields: object) -> str:
    """An alert line in the operator's language; *fallback* (English) when the
    locale has no entry or cannot be read — an alert must never be lost to it."""
    try:
        from navig.core import i18n  # noqa: PLC0415

        text = i18n.t(key, **fields)
    except Exception:  # noqa: BLE001
        return fallback
    return fallback if not text or text == key else text


class ProactiveEngine:
    """
    Engine for proactive assistance.

    Responsibilities:
    1. Polling registered providers (Calendar, Email, etc.)
    2. Analyzing context (schedule, unread messages)
    3. Generating 'Proactive Events' (reminders, drafts)
    4. Running engagement evaluation ticks (greetings, check-ins, feature discovery)
    """

    def __init__(self):
        self.calendar: CalendarProvider | None = MockCalendar()
        self.email: EmailProvider | None = MockEmail()
        self.email_providers: dict = {}  # label -> EmailProvider (multi-account)
        self.running = False
        # The exact callback start() registered. `self.run_checks` builds a NEW bound
        # method on every access and the hook registry unregisters by identity, so
        # stop() must hand back this same object or the handler is never removed.
        self._check_hook = None

        # Initialize TriggerManager
        from navig.commands.triggers import TriggerManager

        self.trigger_manager = TriggerManager()

        # State tracking
        self.last_check: datetime | None = None
        self.last_check_status: str = "never"  # never, success, error
        self.last_error: str | None = None
        self.is_checking: bool = False
        self.provider_status: dict = {"calendar": "mock", "email": "mock"}

        # Engagement coordinator (lazy-loaded)
        self._engagement = None
        self._engagement_tick_counter = 0
        # Strong references to background tasks to prevent silent GC before completion.
        self._background_tasks: set = set()
        # Which alerts already reached the operator (lazy: it touches config_dir()).
        self._ledger = None

    def has_real_provider(self) -> bool:
        """True when at least one calendar or mailbox is actually configured.

        With only the mock providers every check is skipped, so an engine started
        without a real one would poll forever and find nothing.
        """
        if self.calendar is not None and not isinstance(self.calendar, MockCalendar):
            return True
        if self.email_providers:
            return True
        if self.email is not None and not isinstance(self.email, MockEmail):
            return True
        # A registered watcher with something to watch (a locally imported calendar) is a
        # real source too -- it needs no Google account and no mailbox.
        return _watchers_with_work()

    async def _alert_once(
        self, key: str, type_key: str, title: str, body: str, data: dict | None = None
    ) -> bool:
        """Push an alert through the notify router, once per ``key``. Never raises.

        ``proactive:alert`` hooks fire on every poll but nothing listens to them, so
        before this an upcoming meeting or a new email reached nobody. This is the
        delivery; the ledger keeps a 60-second poll from repeating it.
        """
        try:
            if self._ledger is None:
                from navig.agent.proactive.alert_ledger import AlertLedger

                self._ledger = AlertLedger()
            if not self._ledger.claim(key):
                return False
        except Exception:  # noqa: BLE001 — an alert must never break the check loop
            import logging

            logging.getLogger(__name__).debug("proactive alert failed: %s", key, exc_info=True)
            return False
        try:
            from navig.notify.router import dispatch

            result = await dispatch(
                type_key, title, body, data={"source": "proactive", **(data or {})}
            )
            # `dispatch` isolates channel failures and returns them as `ok: False`
            # instead of raising. When every channel it tried failed, give the claim
            # back so the next poll retries — otherwise one locked notification store
            # silently suppresses this alert for good. No channels at all (master
            # off, muted) is the operator's choice and stays claimed.
            channels = (result or {}).get("channels") or []
            if channels and not any(c.get("ok") for c in channels):
                self._ledger.release(key)
                return False
            return True
        except Exception:  # noqa: BLE001 — an alert must never break the check loop
            import logging

            logging.getLogger(__name__).debug("proactive alert failed: %s", key, exc_info=True)
            try:
                self._ledger.release(key)
            except Exception:  # noqa: BLE001
                pass
            return False

    def set_calendar_provider(self, provider: CalendarProvider):
        """Set real calendar provider (e.g., GoogleCalendar)."""
        self.calendar = provider

    def set_email_provider(self, provider: EmailProvider):
        """Set real email provider."""
        self.email = provider

    async def start(self):
        """Start the proactive loop."""
        # Idempotent: a second start() (two near-simultaneous POST /proactive/start, or
        # deck + OS both starting it) must NOT spawn a second polling loop or re-register
        # the hook. `running` is set synchronously here (no await before it), so a racing
        # create_task(start()) sees it True and early-returns before its own loop begins.
        if self.running:
            return
        self.running = True
        ch.info("[Proactive] Engine started. Polling every 60s...")

        # Register core hooks
        self._check_hook = self.run_checks
        register_hook("proactive:check", self._check_hook)

        while self.running:
            await self.run_checks(None)
            await asyncio.sleep(60)

    async def stop(self):
        """Stop the proactive loop."""
        self.running = False
        # Pair the register in start(): the hook registry appends without de-duping, so a
        # start → stop → start cycle that did not unregister would leave TWO run_checks
        # handlers on "proactive:check" — every trigger would then run the full calendar/
        # email scan twice (the is_checking guard resets between sequential handlers).
        if self._check_hook is not None:
            unregister_hook("proactive:check", self._check_hook)
            self._check_hook = None
        ch.info("[Proactive] Engine stopped.")

    async def run_checks(self, event: HookEvent | None):
        """Run all proactive checks."""
        if self.is_checking:
            return

        self.is_checking = True
        self.last_check = datetime.now()
        self.last_error = None

        try:
            from navig.commands.triggers import TriggerEvent, TriggerType

            # Check Calendar
            if self.calendar and not isinstance(self.calendar, MockCalendar):
                self.provider_status["calendar"] = "checking"
                try:
                    now = datetime.now()
                    events = await self.calendar.list_events(
                        now, now + timedelta(hours=2)
                    )
                    self.provider_status["calendar"] = "ok"
                    if events:
                        for evt in events:
                            # An all-day entry is a plan for the day, not a meeting at
                            # 00:00. A provider marks it at the parser (it is never
                            # inferred from a midnight timestamp, which a real midnight
                            # meeting also has), and it gets no "Coming up at 00:00".
                            if getattr(evt, "all_day", False):
                                continue
                            # 1. Fire hook (for logging/other listeners)
                            await trigger_hook(
                                "proactive:alert",
                                action="notify",
                                context={"source": "calendar", "event": evt.title},
                                messages=[
                                    f"Upcoming event: {evt.title} at {evt.start.strftime('%H:%M')}"
                                ],
                            )
                            where = f" · {evt.location}" if evt.location else ""
                            await self._alert_once(
                                f"cal:{evt.id or evt.title}:{evt.start.isoformat()}",
                                "reminder",
                                _t(
                                    "proactive.calendar_soon",
                                    f"Coming up at {evt.start.strftime('%H:%M')}: {evt.title}",
                                    time=evt.start.strftime("%H:%M"),
                                    title=evt.title,
                                ),
                                f"{evt.start.strftime('%H:%M')}–{evt.end.strftime('%H:%M')}{where}",
                                {"kind": "calendar", "event_id": evt.id},
                            )

                            # 2. Fire TriggerManager event (for configured automation)
                            try:
                                # TriggerEvent requires type, source, data
                                te = TriggerEvent(
                                    type=TriggerType.CALENDAR,
                                    source="proactive_engine",
                                    data={
                                        "title": evt.title,
                                        "start": evt.start.isoformat(),
                                        "end": evt.end.isoformat(),
                                        "location": evt.location,
                                        "attendees": evt.attendees or [],
                                    },
                                )
                                self.trigger_manager.process_event(te)
                            except Exception as e:
                                ch.warning(f"Error processing calendar trigger: {e}")
                except Exception as e:
                    self.provider_status["calendar"] = f"error: {str(e)}"
                    ch.warning(f"Error checking calendar: {e}")
            else:
                self.provider_status["calendar"] = "mock"

            # Check Email (multi-account)
            email_sources = {}
            if self.email_providers:
                email_sources = self.email_providers
            elif self.email and not isinstance(self.email, MockEmail):
                email_sources = {"default": self.email}

            for label, email_prov in email_sources.items():
                prov_key = f"email:{label}"
                self.provider_status[prov_key] = "checking"
                try:
                    messages = await email_prov.list_unread(limit=5)
                    self.provider_status[prov_key] = "ok"
                    if messages:
                        for msg in messages:
                            if msg.read:
                                continue

                            # 1. Fire hook
                            await trigger_hook(
                                "proactive:alert",
                                action="notify",
                                context={
                                    "source": "email",
                                    "account": label,
                                    "subject": msg.subject,
                                },
                                messages=[
                                    f"[{label}] Unread email from {msg.sender}: {msg.subject}"
                                ],
                            )
                            await self._alert_once(
                                f"mail:{label}:{msg.id}",
                                "email_new",
                                _t(
                                    "proactive.email_new",
                                    f"New email from {msg.sender}",
                                    sender=msg.sender,
                                ),
                                f"{msg.subject}\n{(msg.snippet or '')[:280]}".strip(),
                                {"kind": "email", "account": label, "message_id": msg.id},
                            )

                            # 2. Fire TriggerManager event
                            try:
                                te = TriggerEvent(
                                    type=TriggerType.EMAIL,
                                    source="proactive_engine",
                                    data={
                                        "subject": msg.subject,
                                        "sender": msg.sender,
                                        "snippet": msg.snippet,
                                        "received_at": msg.received_at.isoformat(),
                                        "id": msg.id,
                                        "account": label,
                                    },
                                )
                                self.trigger_manager.process_event(te)
                            except Exception as e:
                                ch.warning(f"Error processing email trigger: {e}")
                except Exception as e:
                    self.provider_status[prov_key] = f"error: {str(e)}"
                    ch.warning(f"Error checking email ({label}): {e}")

            if not email_sources:
                self.provider_status["email"] = "mock"

            # Registered watchers (the Calendar plugin's agenda). Each decides for itself
            # what is due; a failure in one is its own status line, not the cycle's.
            if _proactive_enabled():
                for name, (tick, _has_work) in list(_WATCHERS.items()):
                    try:
                        await tick()
                        self.provider_status[f"watcher:{name}"] = "ok"
                    except Exception as e:  # noqa: BLE001
                        self.provider_status[f"watcher:{name}"] = f"error: {e}"
                        logging.getLogger(__name__).warning(
                            "proactive watcher %s failed: %s", name, e
                        )
            else:
                for name in _WATCHERS:
                    self.provider_status[f"watcher:{name}"] = "off"

            self.last_check_status = "success"

        except Exception as e:
            self.last_check_status = "error"
            self.last_error = str(e)
            ch.error(f"Proactive check failed: {e}")
        finally:
            self.is_checking = False

        # Run engagement tick (every 15th polling cycle ≈ 15 min at 60s interval)
        self._engagement_tick_counter += 1
        if self._engagement_tick_counter >= 15:
            self._engagement_tick_counter = 0
            self._run_engagement_tick()

    def _run_engagement_tick(self):
        """Run a proactive engagement evaluation."""
        try:
            coordinator = self._get_engagement_coordinator()
            result = coordinator.engagement_tick()
            if result:
                # Schedule as a tracked task so it cannot be silently GC'd.
                import asyncio

                loop = asyncio.get_running_loop()
                task = loop.create_task(
                    trigger_hook(
                        "proactive:engagement",
                        action=result.action.value,
                        context={**(result.metadata or {}), "priority": result.priority},
                        messages=[result.message],
                    )
                )
                self._background_tasks.add(task)

                def _on_done(t: asyncio.Task) -> None:
                    self._background_tasks.discard(t)
                    if not t.cancelled() and t.exception():
                        ch.warning(f"Engagement hook failed: {t.exception()}")

                task.add_done_callback(_on_done)
        except Exception as e:
            ch.warning(f"Engagement tick error: {e}")

    def _get_engagement_coordinator(self):
        """Lazy-load the engagement coordinator."""
        if self._engagement is None:
            from navig.agent.proactive.engagement import get_engagement_coordinator

            self._engagement = get_engagement_coordinator()
        return self._engagement

    def record_user_message(
        self, message_type: str = "chat", command: str | None = None
    ):
        """
        Record a user interaction for engagement tracking.
        Call from message handlers to keep the state tracker updated.
        """
        try:
            coordinator = self._get_engagement_coordinator()
            coordinator.state.record_interaction(
                message_type=message_type, command=command
            )
        except Exception:
            pass  # Non-critical

    def init_providers(self):
        """Initialize providers from configuration."""
        import os

        from navig.agent.proactive.imap_email import get_email_provider
        from navig.config import get_config_manager

        cm = get_config_manager()
        global_config = cm.global_config or {}
        from navig.core.coerce import coerce_bool  # noqa: PLC0415

        def _section(name: str) -> dict:
            # `navig proactive setup` writes `proactive.<name>`; older configs (and the
            # docs before it) used a top-level `<name>`. Reading only the top level kept
            # every setup-made provider on the mocks, so the watcher never started.
            proactive = global_config.get("proactive")
            nested = proactive.get(name) if isinstance(proactive, dict) else None
            if isinstance(nested, dict) and nested.get("provider"):
                # Switched off in the documented place means off, not "try the old key".
                return nested if coerce_bool(nested.get("enabled"), default=True) else {}
            top = global_config.get(name)
            return top if isinstance(top, dict) else {}

        # Calendar
        cal_conf = _section("calendar")
        provider_name = cal_conf.get("provider")
        if provider_name in ("ics", "caldav"):
            try:
                from navig_calendar.ics import (  # noqa: PLC0415
                    CalDAVProvider,
                    ICSCalendarProvider,
                )

                if provider_name == "ics" and cal_conf.get("url"):
                    self.calendar = ICSCalendarProvider(url=cal_conf.get("url"))
                elif provider_name == "caldav" and cal_conf.get("url"):
                    self.calendar = CalDAVProvider(
                        url=cal_conf.get("url"),
                        username=cal_conf.get("username"),
                        password=cal_conf.get("password"),
                    )
            except Exception as e:  # noqa: BLE001 -- plugin absent or misconfigured
                ch.warning(f"Failed to init {provider_name} calendar: {e}")
        elif provider_name == "google":
            try:
                # Imported HERE, not at the top of this method. `google_calendar` imports
                # google.auth / google_auth_oauthlib / googleapiclient at module scope, and
                # none of them is a navig dependency -- not in `pyproject.toml` at all, as a
                # requirement or an extra. A top-level import therefore raised
                # ModuleNotFoundError on every default install, so `get_proactive_engine()`
                # (its only caller) was unusable for anyone who had not separately installed
                # Google's client libraries -- whether or not they use Google Calendar.
                #
                # The degradation was already designed: this try/except exists to turn a
                # provider failure into a warning, and `proactive/__init__.py` guards the
                # same import with `except ImportError: GoogleCalendar = None`. Only this
                # call site bypassed it. Inside the branch, a missing library is caught here
                # and reported like any other provider failure.
                from navig.agent.proactive.google_calendar import GoogleCalendar

                creds = cal_conf.get("credentials_path")
                self.calendar = (
                    GoogleCalendar(credentials_path=os.path.expanduser(str(creds)))
                    if creds
                    else GoogleCalendar()
                )
            except Exception as e:
                ch.warning(f"Failed to init Google Calendar: {e}")

        # Email (single provider from global config)
        email_conf = _section("email")
        email_provider_name = email_conf.get("provider")
        if email_provider_name:
            addr = email_conf.get("address") or os.environ.get("NAVIG_EMAIL_ADDRESS")
            pwd = None
            provider_key = str(email_provider_name).strip().lower()

            # AUDIT DECISION:
            # Correct: vault-first keeps secrets out of flat config.
            # Non-breaking: env and plaintext config passwords still resolve as fallback.
            # Simpler alternatives would keep relying on plaintext secrets.
            try:
                if provider_key:
                    from navig.vault import get_vault

                    secret = get_vault().get_secret(
                        provider_key,
                        key="password",
                        caller="proactive.engine",
                    )
                    if secret:
                        pwd = secret.reveal()
            except Exception:
                # Vault lookup failure should not stop env/config fallback.
                pwd = None

            if not pwd:
                pwd = os.environ.get("NAVIG_EMAIL_PASSWORD")
            if not pwd:
                pwd = email_conf.get("password")
                # `navig proactive setup` stores a `${VAR}` reference, never the secret.
                if isinstance(pwd, str) and pwd.startswith("${") and pwd.endswith("}"):
                    pwd = os.environ.get(pwd[2:-1], "")
                elif pwd:
                    ch.warning(
                        "Using plaintext email password from config. "
                        "Run 'navig email setup <provider>' to migrate to vault."
                    )

            if addr and pwd:
                try:
                    self.email = get_email_provider(
                        email_provider_name,
                        addr,
                        pwd,
                        host=email_conf.get("host") or email_conf.get("imap_host"),
                        port=email_conf.get("port"),
                    )
                except Exception as e:
                    ch.warning(f"Failed to init Email Provider: {e}")

        # Multi-account email from agent config
        try:
            from navig.agent.config import AgentConfig

            agent_cfg = AgentConfig.load()
            for acct in agent_cfg.ears.email_accounts:
                if not acct.enabled:
                    continue
                addr = acct.address
                pwd = acct.password
                if not addr or not pwd:
                    continue
                # Resolve env vars in password
                if pwd.startswith("${") and pwd.endswith("}"):
                    pwd = os.environ.get(pwd[2:-1], "")
                if not pwd:
                    ch.warning(f"Email password not set for {acct.label or addr}")
                    continue
                try:
                    provider = get_email_provider(
                        acct.provider,
                        addr,
                        pwd,
                        host=acct.imap_host,
                        port=acct.imap_port,
                    )
                    label = acct.label or addr
                    self.email_providers[label] = provider
                    # Set first configured account as default single provider
                    if isinstance(self.email, MockEmail):
                        self.email = provider
                except Exception as e:
                    ch.warning(f"Failed to init email for {acct.label or addr}: {e}")
        except Exception:
            pass  # Agent config not available


# Singleton instance, built on FIRST USE rather than at import.
#
# `_engine = ProactiveEngine()` at module scope made importing this module do disk I/O:
# `__init__` constructs a `TriggerManager`, which mkdirs `<config_dir>/triggers`, and
# reaching `config_dir()` builds the ConfigManager, which mkdirs the config root and its
# subdirs. At import that happens before any test isolation can apply, so it landed in the
# operator's REAL ~/.navig -- measured at 33 of the 37 remaining mkdirs there during a full
# suite run. It is also work every consumer of this module paid whether or not it ever
# asked for the engine.
_engine: ProactiveEngine | None = None
_initialized = False


def get_proactive_engine() -> ProactiveEngine:
    """The process-wide proactive engine, constructed on first request."""
    global _engine, _initialized
    if _engine is None:
        _engine = ProactiveEngine()
    if not _initialized:
        _engine.init_providers()
        _initialized = True
    return _engine


def ensure_running() -> bool:
    """Start the engine if it has work now and is not running. True when it (already) runs.

    The gateway decides once, at boot, whether there is anything to watch. A source added
    afterwards -- the first calendar imported into a fresh brain -- would otherwise wait for
    a restart. Must be called from the gateway's event loop; anywhere else it is a no-op.
    """
    if not _proactive_enabled():
        return False
    engine = get_proactive_engine()
    if engine.running:
        return True
    if not engine.has_real_provider():
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    from navig.core.background import spawn  # noqa: PLC0415

    spawn(engine.start())
    return True
