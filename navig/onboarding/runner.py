from __future__ import annotations

import os
import socket
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from navig.platform.paths import config_dir

from .engine import EngineConfig, EngineState, OnboardingEngine
from .genesis import load_or_create
from .steps import build_step_registry

if TYPE_CHECKING:
    from rich.console import Console as RichConsole

# Maximum number of step-revisit loops allowed in a single session.
_MAX_REVISIT_DEPTH = 20


def _get_console() -> RichConsole | None:
    """Return a Rich Console writing to stdout, or None if Rich is unavailable."""
    try:
        from rich.console import Console as _RichConsole  # noqa: PLC0415
    except Exception:
        return None

    try:
        from navig.console_helper import get_console as _ch_get_console

        console = _ch_get_console()
        return console if console is not None else _RichConsole()
    except Exception:
        return _RichConsole()


def onboarding_finished(navig_dir: Path) -> bool:
    """True when ``onboarding.json`` records a run that reached its end.

    The engine writes the artifact after EVERY step and leaves ``completedAt`` empty
    until the last one, so the file existing only means setup *started*. Measured on a
    clean Ubuntu VM: closing the terminal at step 7 of 22 left the file behind, and
    ``navig init`` then reported "already configured" and never offered steps 8-22.

    Anything this cannot read as an unfinished run — a legacy artifact without the key,
    or an unreadable file — counts as finished: that was the behaviour before, and a
    failed read must not re-run setup over an install that may be complete.
    """
    import json

    artifact = navig_dir / "onboarding.json"
    if not artifact.exists():
        return False
    try:
        data = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(data, dict) or "completedAt" not in data:
        return True
    return bool(data.get("completedAt"))


def should_auto_run_onboarding(argv: Sequence[str] | None = None) -> bool:
    """Return True when first-run onboarding should execute for this invocation."""
    # Distinguish None (use sys.argv) from [] (explicitly empty — no argv in context).
    args = list(sys.argv if argv is None else argv)
    raw_args = args[1:]

    if os.getenv("NAVIG_SKIP_ONBOARDING") == "1":
        return False

    if os.getenv("NAVIG_ONBOARDING_ACTIVE") == "1":
        return False

    if any(v in os.environ for v in ("_NAVIG_COMPLETE", "COMP_WORDS", "_TYPER_COMPLETE")):
        return False

    # A `--json` invocation is programmatic: stdout must carry exactly one
    # machine-readable document, and the caller is a script that can never
    # answer the wizard (some steps prompt even without a TTY and pause setup
    # on EOF). Skip first-run onboarding entirely — the next human invocation
    # runs it. Deliberately a cheap argv scan: nothing has parsed argv yet at
    # this point in the bootstrap, and a Typer-level parse would be wrong here.
    if "--json" in raw_args:
        return False

    navig_dir = config_dir()
    if (navig_dir / "onboarding.json").exists():
        return False

    if any(flag in raw_args for flag in ("-v", "--version", "-h", "--help")):
        return False

    from navig.cli.registration import extract_non_global_tokens

    command_tokens = extract_non_global_tokens(raw_args)
    if not command_tokens:
        return False

    # `config` is plumbing — installers and join scripts run `navig config set …`
    # on a fresh machine; a 22-step interactive wizard must never pre-empt it
    # (seen: the LAN join one-liner stalled on the AI-provider prompt).
    #
    # `mcp` is worse than plumbing: `navig mcp serve` IS the JSON-RPC transport, and
    # stdout is the protocol stream. There is no human at the keyboard — a client (Claude
    # Desktop, Cline, goose, a container health check) spawned the process — so the wizard
    # can only corrupt the handshake or hang the client. Measured in a clean container:
    # the 13-step onboarding ran before `initialize`, printing a welcome banner and a
    # telemetry ping into the stream, and a directory's introspection only survived
    # because mcp-proxy buffered it. Every `mcp` subcommand is programmatic by definition.
    #
    # `setup` IS guided setup (navig.onboarding.journey): running the terminal wizard
    # in front of it would put two setups on screen, one inside the other.
    # `init` runs its own wizard. Bare `navig init` IS the onboarding command: a
    # pre-dispatch run would send the setup transcript to stderr (so `navig init >log`
    # lost it) and leave the command itself reporting "already configured". And
    # `navig init --profile X` is the non-interactive installer pipeline ("Run
    # installer profile without wizard") — a wizard in front of `install.sh -p
    # server` would stall every scripted profile install.
    skip_cmds = {
        "config", "help", "init", "mcp", "onboard", "quickstart", "service", "setup", "update", "version",
    }
    if command_tokens[0] in skip_cmds:
        return False

    # A device that JOINED an existing NAVIG (the LAN join scripts set
    # `onboarding.role: node`) is configured already: the brain wizard — AI
    # keys, Telegram, cloud deploys — is the wrong question for it. `navig init`
    # still runs the wizard on request.
    if configured_role(navig_dir) == "node":
        return False

    return True


def configured_role(navig_dir) -> str:
    """``onboarding.role`` / ``brain.role`` from config.yaml — ``"brain"`` unless joined.

    Read straight from the file (this runs before the CLI dispatches; no ConfigManager
    boot). Unreadable or absent → the default ``"brain"``.

    The Brain roles (``brain`` / ``all-in-one`` / ``client`` / ``executor``) are the same
    four choices the installer and ``navig brain roles`` expose, so this maps them onto
    the one question the wizard asks: "is this a brain, or a node that joined one?".
    Legacy ``node`` keeps meaning a joined device.
    """
    try:
        import yaml

        raw = yaml.safe_load((navig_dir / "config.yaml").read_text(encoding="utf-8")) or {}
        role = ""
        if isinstance(raw, dict):
            role = str((raw.get("onboarding") or {}).get("role") or "")
            if not role:
                role = str((raw.get("brain") or {}).get("role") or "")
        role = role.strip().lower()
    except Exception:  # noqa: BLE001 — a missing/garbled config is just "not a node"
        return "brain"
    if not role:
        return "brain"
    try:
        from navig.brain.lease import ROLE_CLIENT, ROLE_EXECUTOR, normalize_role

        return "node" if normalize_role(role) in (ROLE_CLIENT, ROLE_EXECUTOR) else "brain"
    except Exception:  # noqa: BLE001 — brain module unavailable: keep the legacy test
        return "node" if role in ("node", "client", "executor") else "brain"


def _repair_missing_identity(navig_dir) -> None:
    """Re-mint the node identity when onboarding.json says ``sigil-genesis`` completed
    but ``entity.json`` is absent.

    A broken release recorded the step completed without ever writing the entity, and
    nothing re-runs it: a configured install returns before the steps are built, and
    the engine skips a step the artifact marks completed before ``verify()`` is asked.
    ``ensure_sigil`` is idempotent and refuses to mint over a present-but-unreadable
    file, so this only ever fills a genuine gap.
    """
    import json  # noqa: PLC0415
    import logging  # noqa: PLC0415

    artifact = navig_dir / "onboarding.json"
    try:
        raw = json.loads(artifact.read_text(encoding="utf-8"))
        steps = raw.get("steps") if isinstance(raw, dict) else None
        recorded = any(
            isinstance(s, dict) and s.get("id") == "sigil-genesis" and s.get("status") == "completed"
            for s in (steps or [])
        )
        if not recorded:
            return
        from navig.identity.sigil_store import ensure_sigil, entity_exists  # noqa: PLC0415

        if not entity_exists():
            ensure_sigil()
    except Exception as exc:  # noqa: BLE001 — never block onboarding on the repair
        logging.getLogger(__name__).debug("identity repair skipped: %s", exc)


def run_engine_onboarding(
    *,
    force: bool = False,
    jump_to_step: str | None = None,
    show_banner: bool = True,
    respect_skip_env: bool = False,
    skip_if_configured: bool = True,
    include_optional: bool = True,
    _revisit_depth: int = 0,
    _revisit_step: str = "",
) -> EngineState | None:
    """Run canonical engine onboarding and return final state, or None if skipped.

    ``include_optional=False`` is the automatic first-run shape: essential +
    recommended steps only (plus the closing review). The optional
    integrations (voice, Matrix, Telegram, Lighthouse, deck deploy, email,
    social, runtime secrets, skills) are listed under "Add later" instead of
    being asked one by one on someone's very first command.
    """
    if respect_skip_env and os.getenv("NAVIG_SKIP_ONBOARDING") == "1":
        return None

    navig_dir = config_dir()
    if (navig_dir / "onboarding.json").exists() and not force:
        _repair_missing_identity(navig_dir)
    # Skip a re-run on an already-configured install unless the caller is forcing a
    # reconfigure or jumping to a specific step. ``skip_if_configured`` lets callers
    # opt out of this no-op; it defaults on, preserving prior behaviour.
    # An artifact from an interrupted run is NOT configured: the engine resumes it,
    # skipping the steps it already completed.
    resuming = (navig_dir / "onboarding.json").exists() and not onboarding_finished(navig_dir)
    if skip_if_configured and not force and not jump_to_step and onboarding_finished(navig_dir):
        return None

    cfg = EngineConfig(
        navig_dir=navig_dir,
        node_name=socket.gethostname(),
        reset=force,
        jump_to_step=jump_to_step,
        rerun=frozenset({_revisit_step, "review"}) if _revisit_step else frozenset(),
    )
    genesis = load_or_create(navig_dir, name=socket.gethostname())
    steps = build_step_registry(cfg, genesis)
    all_step_ids = {step.id for step in steps}
    deferred: list[object] = []
    if _revisit_step:
        # Only the chosen step and a fresh review; every other record stays as it is.
        steps = [s for s in steps if s.id in cfg.rerun]
    elif not include_optional and not jump_to_step:
        deferred = [s for s in steps if _is_deferrable(s)]
        steps = [s for s in steps if not _is_deferrable(s)]
    step_tiers = {step.id: getattr(step, "tier", "essential") for step in steps}
    step_total = len(steps)
    started = {"n": 0}
    started_ids: set[str] = set()

    # Initialise a stdout console once so that ANSI/VT processing is enabled for
    # the entire wizard session — including on Windows where it must be activated
    # per handle.  Reusing the same instance avoids repeated handle probing.
    _con = _get_console()

    def _con_print(text: str) -> None:
        """Write *text* via Rich console when available, falling back to stdout."""
        if _con is not None:
            _con.print(text)
        else:
            sys.stdout.write(text.rstrip("\n") + "\n")
            sys.stdout.flush()

    def _progress(step: object) -> None:
        started["n"] += 1
        started_ids.add(getattr(step, "id", ""))
        title = getattr(step, "title", str(step))
        if jump_to_step:
            # In targeted-jump mode the total-step fraction is misleading
            # (only the target step plus its tail run). Use ordinal only.
            msg = f"  [step {started['n']}] · {title}..."
            if _con is not None:
                _con.print(msg, markup=False)  # markup=False prevents [step N] being treated as a tag
            else:
                sys.stdout.write(msg + "\n")
                sys.stdout.flush()
        else:
            pct = int((started["n"] / max(step_total, 1)) * 100)
            tier = getattr(step, "tier", "essential")
            if _con is not None:
                _con.print(
                    f"  [{started['n']}/{step_total} {pct:>3}%] [dim]·[/dim] {title}"
                    f" [dim]({tier})[/dim]..."
                )
            else:
                sys.stdout.write(f"  [{started['n']}/{step_total} {pct:>3}%] · {title} ({tier})...\n")
                sys.stdout.flush()

    engine = OnboardingEngine(cfg, steps, on_step_start=_progress)

    if show_banner:
        if force:
            _con_print(
                "\n  [bold]Welcome back[/bold] — reconfiguring your existing NAVIG installation."
            )
            _con_print(
                "  Your previous settings will be preserved where not overwritten.\n"
            )
        elif resuming and not jump_to_step:
            _con_print(
                "\n  [bold]Resuming setup[/bold] where it stopped — finished steps are skipped."
            )
            _con_print(
                "  Set [dim]NAVIG_SKIP_ONBOARDING=1[/dim] to skip automatic setup.\n"
            )
        else:
            _con_print("\n  [bold]Welcome to NAVIG[/bold] — let's set up this computer.")
            _con_print(
                f"  [dim]{step_total} quick steps. Press Enter to accept a default; "
                "everything can be changed later.[/dim]"
            )
            _con_print(
                "  [dim]Adding this computer to a NAVIG you already run? Use the join page\n"
                "  on that machine instead (http://<its-address>:8789/install).[/dim]"
            )
            _con_print(
                "  [dim]Skip automatic setup: set NAVIG_SKIP_ONBOARDING=1[/dim]\n"
            )

    previous_guard = os.getenv("NAVIG_ONBOARDING_ACTIVE")
    os.environ["NAVIG_ONBOARDING_ACTIVE"] = "1"
    try:
        state = engine.run()
    finally:
        if previous_guard is None:
            os.environ.pop("NAVIG_ONBOARDING_ACTIVE", None)
        else:
            os.environ["NAVIG_ONBOARDING_ACTIVE"] = previous_guard

    # If the review step asked to revisit a specific step, re-run from there.
    # Limit recursion to avoid infinite loops.
    # A review record left by an earlier run is history, not a new request.
    if (
        not state.interrupted_at
        and "review" in started_ids
        and _revisit_depth < _MAX_REVISIT_DEPTH
    ):
        review_record = next((s for s in state.steps if s.id == "review"), None)
        revisit_target = (review_record.output or {}).get("jumpTo", "") if review_record else ""
        if revisit_target and revisit_target not in all_step_ids:
            _con_print(f"\n  Unknown step: {revisit_target} — nothing was changed.\n")
        elif revisit_target:
            _con_print(f"\n  Revisiting step: {revisit_target} …\n")
            return run_engine_onboarding(
                show_banner=False,
                respect_skip_env=False,
                skip_if_configured=False,
                _revisit_depth=_revisit_depth + 1,
                _revisit_step=revisit_target,
            )

    if show_banner:
        if state.interrupted_at:
            _con_print("\n  [yellow]Setup paused.[/yellow] Run [bold]navig init[/bold] to resume.\n")
        else:
            _con_print(
                "\n  [green]Setup complete.[/green] Run [bold]navig --help[/bold] to get started.\n"
            )
        _print_verification_dashboard(state, step_tiers, _con)
        if deferred and not state.interrupted_at:
            _con_print("\n  [bold]Add later[/bold] [dim](whenever you want):[/dim]")
            for step in deferred:
                _con_print(f"    [dim]·[/dim] {getattr(step, 'title', getattr(step, 'id', step))}")
            _con_print("  [dim]Run[/dim] [bold]navig init --reconfigure[/bold] [dim]to set any of these up.[/dim]\n")

    return state


# Kept in the automatic first run even though its tier is "optional": it is the
# closing summary, not an integration.
_ALWAYS_RUN = frozenset({"review"})


def _is_deferrable(step: object) -> bool:
    return getattr(step, "tier", "essential") == "optional" and getattr(step, "id", "") not in _ALWAYS_RUN


def _print_verification_dashboard(
    state: EngineState,
    step_tiers: dict[str, str],
    con: RichConsole | None = None,
) -> None:
    status_counts = Counter(rec.status for rec in state.steps)
    tier_counts = Counter(step_tiers.get(rec.id, "essential") for rec in state.steps)
    total = max(len(state.steps), 1)
    completed = status_counts.get("completed", 0)
    finished_pct = int((completed / total) * 100)

    def _out(text: str) -> None:
        if con is not None:
            con.print(text)
        else:
            sys.stdout.write(text + "\n")

    _out("  [bold]Verification summary[/bold]" if con else "  Verification summary")
    _out("  [dim]───────────────────[/dim]" if con else "  ───────────────────")
    completed_count = status_counts.get("completed", 0)
    skipped_count = status_counts.get("skipped", 0)
    failed_count = status_counts.get("failed", 0)
    if con:
        fail_open = "[red]" if failed_count else "[dim]"
        fail_close = "[/red]" if failed_count else "[/dim]"
        _out(
            f"  Steps:  [green]✔ completed={completed_count}[/green]"
            f"  [dim]• skipped={skipped_count}[/dim]"
            f"  {fail_open}✖ failed={failed_count}{fail_close}"
        )
    else:
        _out(
            f"  Steps: ✔ completed={completed_count}  • skipped={skipped_count}  ✖ failed={failed_count}"
        )
    _out(f"  Completion: {finished_pct}%")
    if state.interrupted_at:
        _out(f"  State: interrupted at {state.interrupted_at}")
    else:
        _out("  State: [green]finished ✔[/green]" if con else "  State: finished ✔")

    _out(
        f"  Tiers: essential={tier_counts.get('essential', 0)}"
        f"  recommended={tier_counts.get('recommended', 0)}"
        f"  optional={tier_counts.get('optional', 0)}"
    )

    # Brain · Reachability · Deck — answer "where does this run and how do I open
    # it?" right on the final screen (reuses the `navig service status` summary).
    try:
        from navig.commands.service import gateway_label, reachability_summary

        s = reachability_summary()
        _out("")
        _out("  [bold]This brain[/bold]" if con else "  This brain")
        _out("  [dim]──────────[/dim]" if con else "  ──────────")
        _out(f"  Gateway:      {s['gateway_url']}  ({gateway_label()})")
        _out(f"  Reachability: {s['mode']}  ({s['reach_url']})")
        _out(f"  Deck URL:     {s['deck_url']}")
        if con:
            _out("  Open the deck: [bold]navig deck open[/bold]   (or browse the URL above)")
        else:
            _out("  Open the deck: navig deck open   (or browse the URL above)")
    except Exception:  # noqa: BLE001
        pass

    # Show recommended next command if any recommended steps are incomplete
    recommended_unfinished = [
        rec for rec in state.steps
        if step_tiers.get(rec.id) == "recommended" and rec.status in ("skipped", "failed", "pending")
    ]
    if recommended_unfinished:
        # The AI provider is the one a newcomer skips (no key yet); point at that step
        # rather than at a full re-run of the wizard they just finished.
        skipped_ai = any(rec.id == "ai-provider" for rec in recommended_unfinished)
        _out("  Recommended next command:")
        _out("    navig init --provider" if skipped_ai else "    navig init --reconfigure")

    deferred = _deferred_integration_commands(state, step_tiers)
    if deferred:
        col_width = max(len(cmd) for cmd, _ in deferred)
        _out("  Deferred integrations:")
        for cmd, description in deferred:
            if con:
                _out(f"    [dim]-[/dim] [bold]{cmd:<{col_width}}[/bold]  {description}")
            else:
                _out(f"    - {cmd:<{col_width}}  {description}")
    _out("")


# The ONE canonical map of "deferred integration → (command that finishes it, why it
# matters)". Every command here MUST actually exist: matrix/email/social/telegram have no
# top-level `<x> setup` verb (`navig matrix setup` exits 2), so those are finished by
# re-running the wizard — `navig init --reconfigure` revisits exactly those steps.
# Lighthouse/deck have real deploy verbs.
#
# This lives at module scope, and is a SINGLE SOURCE OF TRUTH, because it had a second,
# hand-copied twin in navig/tui/screens/review.py that still advertised the fake
# `navig matrix setup` / `navig social setup` long after this one was fixed. Two copies
# drift; one does not. `tests/onboarding/test_onboarding_operator_fixes.py` asserts every
# command here resolves in the CLI.
INTEGRATION_FIX_HINTS: dict[str, tuple[str, str]] = {
    "matrix": ("navig init --reconfigure", "receive alerts and run commands via Matrix chat"),
    "email": ("navig init --reconfigure", "SMTP notifications for workflows and alerts"),
    "social-networks": ("navig init --reconfigure", "social network integrations (Twitter/X, etc.)"),
    "telegram-bot": ("navig init --reconfigure", "receive alerts and run commands via Telegram bot"),
    "lighthouse": ("navig lighthouse deploy", "always-on access (Telegram/SMS/remote deck) with no tunnel"),
    "deck-deploy": ("navig miniapp deploy", "publish your own Deck UI / Telegram Mini App to Cloudflare"),
}


def _deferred_integration_commands(
    state: EngineState,
    step_tiers: dict[str, str],
) -> list[tuple[str, str]]:
    status_by_id = {rec.id: rec.status for rec in state.steps}

    deferred: list[tuple[str, str]] = []
    for step_id, (cmd, description) in INTEGRATION_FIX_HINTS.items():
        if step_tiers.get(step_id) != "optional":
            continue
        if status_by_id.get(step_id) in ("skipped", "failed"):
            deferred.append((cmd, description))
    return deferred
