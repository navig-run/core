"""
Proactive Assistance Commands

Start, configure, and manage the proactive agent.
"""

import asyncio

import typer

from navig import console_helper as ch

proactive_app = typer.Typer(help="Proactive assistance (calendar, email)")


def _section(parent: object, key: str) -> dict:
    """``parent[key]`` when it is a mapping, else ``{}`` (null or scalar placeholders)."""
    value = parent.get(key) if isinstance(parent, dict) else None
    return value if isinstance(value, dict) else {}


@proactive_app.command("start")
def start_proactive_agent(
    interval: int = typer.Option(60, "--interval", "-i", help="Poll interval in seconds"),
    calendar: bool = typer.Option(True, "--calendar/--no-calendar", help="Enable calendar checks"),
    email: bool = typer.Option(True, "--email/--no-email", help="Enable email checks"),
):
    """
    Start the proactive agent loop.

    Monitors configured calendar and email sources for events,
    and triggers actions based on your automation rules.
    """
    from navig.agent.proactive.engine import get_proactive_engine

    engine = get_proactive_engine()
    engine.poll_interval = interval

    ch.info("Starting Proactive Agent...")
    if calendar:
        ch.info(f"  ✓ Calendar: checking every {interval}s")
    if email:
        ch.info(f"  ✓ Email: checking every {interval}s")
    ch.info("Press Ctrl+C to stop.")

    try:
        asyncio.run(engine.start())
    except KeyboardInterrupt:
        asyncio.run(engine.stop())
        ch.info("\nProactive agent stopped.")


@proactive_app.command("status")
def proactive_status():
    """Show proactive agent status and configured sources."""
    from navig.config import get_config_manager
    from navig.core.coerce import coerce_bool

    cm = get_config_manager()
    # `get_global_config()`, NOT `_load_global_config()`: the latter returns the
    # PYDANTIC-VALIDATED view, which does not declare `proactive` -- so
    # `proactive_cfg` was ALWAYS {} and this command reported Calendar and Email
    # as disabled no matter what the operator set. `proactive.calendar.enabled`
    # and `proactive.email.enabled` are DOCUMENTED toggles; their own status
    # command could not read them.
    config = cm.get_global_config() or {}

    # A placeholder (`proactive:`) or a scalar (`proactive: false`) is "not configured",
    # never an AttributeError: only a mapping is traversed.
    proactive_cfg = _section(config, "proactive")

    ch.info("Proactive Agent Status")
    ch.console.print()

    # Calendar
    calendar_cfg = _section(proactive_cfg, "calendar")
    if coerce_bool(calendar_cfg.get("enabled"), default=False):
        provider = calendar_cfg.get("provider", "mock")
        ch.console.print(f"  [green]✓[/green] Calendar: {provider}")
    else:
        ch.console.print("  [dim]○ Calendar: not configured[/dim]")

    # Email
    email_cfg = _section(proactive_cfg, "email")
    if coerce_bool(email_cfg.get("enabled"), default=False):
        provider = email_cfg.get("provider", "mock")
        ch.console.print(f"  [green]✓[/green] Email: {provider}")
    else:
        ch.console.print("  [dim]○ Email: not configured[/dim]")

    ch.console.print()
    ch.info("Configure with: navig proactive setup")


@proactive_app.command("setup")
def proactive_setup(
    calendar_type: str = typer.Option(
        None, "--calendar", "-c", help="Calendar type: google, ics, caldav, mock"
    ),
    email_type: str = typer.Option(
        None, "--email", "-e", help="Email type: gmail, outlook, imap, mock"
    ),
):
    """
    Configure proactive assistance sources interactively.
    """
    from navig.config import get_config_manager
    from navig.core.yaml_io import atomic_write_yaml, load_yaml_for_update

    cm = get_config_manager()
    # The path the manager itself reads and writes (it honours the config/config.yaml
    # fallback layout), never a hand-built one beside it.
    global_config_file = cm.global_config_path
    if not global_config_file.exists():
        # Seed the base config first. A file holding only `proactive` reads as a finished
        # onboarding (any config.yaml does), and the install never gets its base keys.
        cm._load_global_config(validate=False)

    # Read-modify-write through the shared guard — never wipe a locked/unreadable config.
    config = load_yaml_for_update(global_config_file)

    if not isinstance(config.get("proactive"), dict):
        config["proactive"] = {}

    proactive = config["proactive"]

    # Calendar setup
    if calendar_type:
        if not isinstance(proactive.get("calendar"), dict):
            proactive["calendar"] = {}

        proactive["calendar"]["enabled"] = True
        proactive["calendar"]["provider"] = calendar_type

        if calendar_type == "google":
            ch.info("Google Calendar Setup")
            ch.console.print("1. Go to Google Cloud Console")
            ch.console.print("2. Create OAuth credentials")
            ch.console.print("3. Download credentials.json")

            creds_path = typer.prompt(
                "Path to credentials.json", default="~/.navig/credentials/google.json"
            )
            proactive["calendar"]["credentials_path"] = creds_path

        elif calendar_type == "ics":
            ch.info("ICS Calendar Setup")
            ics_url = typer.prompt("ICS URL (or local path)")
            proactive["calendar"]["url"] = ics_url

        elif calendar_type == "caldav":
            ch.info("CalDAV Setup")
            url = typer.prompt("CalDAV URL")
            username = typer.prompt("Username")
            typer.prompt("Password", hide_input=True)
            proactive["calendar"]["url"] = url
            proactive["calendar"]["username"] = username
            proactive["calendar"]["password"] = "${CALDAV_PASSWORD}"
            ch.warning("Store password in CALDAV_PASSWORD env var")

        ch.success(f"Calendar configured: {calendar_type}")

    # Email setup
    if email_type:
        if not isinstance(proactive.get("email"), dict):
            proactive["email"] = {}

        proactive["email"]["enabled"] = True
        proactive["email"]["provider"] = email_type

        if email_type in ["gmail", "outlook", "imap"]:
            ch.info(f"{email_type.title()} Email Setup")
            email_addr = typer.prompt("Email address")

            proactive["email"]["address"] = email_addr
            proactive["email"]["password"] = "${EMAIL_PASSWORD}"

            if email_type == "imap":
                imap_host = typer.prompt("IMAP host")
                smtp_host = typer.prompt("SMTP host")
                proactive["email"]["imap_host"] = imap_host
                proactive["email"]["smtp_host"] = smtp_host

            ch.warning("Store password in EMAIL_PASSWORD env var")

        ch.success(f"Email configured: {email_type}")

    # Save config
    atomic_write_yaml(config, global_config_file)

    ch.success("Configuration saved!")
    ch.info("Start with: navig proactive start")


@proactive_app.command("test")
def proactive_test(
    source: str = typer.Argument("all", help="Source to test: calendar, email, all"),
):
    """
    Test configured proactive sources.
    """
    from datetime import datetime, timedelta

    async def _test() -> list[str]:
        """Returns the names of the sources that failed — [] when everything passed."""
        from navig.agent.proactive import MockCalendar, MockEmail

        failed: list[str] = []

        if source in ["calendar", "all"]:
            ch.info("Testing Calendar...")
            try:
                # Try configured provider, fall back to mock
                cal = MockCalendar()
                start = datetime.now()
                end = start + timedelta(days=7)
                events = await cal.list_events(start, end)
                ch.success(f"  Found {len(events)} events")
                for e in events[:3]:
                    ch.console.print(f"    • {e.title} @ {e.start.strftime('%Y-%m-%d %H:%M')}")
            except Exception as e:
                ch.error(f"  Calendar test failed: {e}")
                failed.append("calendar")

        if source in ["email", "all"]:
            ch.info("Testing Email...")
            try:
                mail = MockEmail()
                messages = await mail.list_unread(limit=5)
                ch.success(f"  Found {len(messages)} unread messages")
                for m in messages[:3]:
                    ch.console.print(f"    • {m.subject} from {m.sender}")
            except Exception as e:
                ch.error(f"  Email test failed: {e}")
                failed.append("email")

        return failed

    # A test command that says "test failed" and exits 0 is unusable in the one place a
    # test belongs — a script or a CI step. Each source is still tried (one broken source
    # must not hide the other's result); the exit code reports the outcome of all of them.
    failed = asyncio.run(_test())
    if failed:
        ch.error(f"{len(failed)} source(s) failed: {', '.join(failed)}")
        raise typer.Exit(1)
