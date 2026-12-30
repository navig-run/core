"""navig body — the body record a space owns (metrics.csv).

The counterpart to ``navig habit``: habits are things you *do*, body metrics are
things you *measure*. They live in different files, and in this operator's setup
in different spaces — the growth space keeps the discipline, the health space
keeps the numbers and the medicine. ``navig body meds`` is that medicine inventory,
stored through :mod:`navig.spaces.med_inventory`.

**Why this is not ``navig health``:** that name is already an alias for
``navig stack``, which runs cross-service *system* health checks. Two different
meanings of "health" under one verb would be a trap for whoever typed it next.

Storage goes through :mod:`navig.spaces.body_metrics`, which the Telegram card
also writes through — the gateway must not import this module to record a tap.

Never diagnoses, never prescribes, never suggests a dose. Where a number is
unusual it says so neutrally and points at a real appointment.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, NoReturn

import typer
from rich.markup import escape

from navig import console_helper as ch
from navig.console_helper import Table
from navig.platform.paths import resolve_user_path
from navig.spaces import body_metrics as bm
from navig.spaces import med_inventory as mi

body_app = typer.Typer(
    name="body",
    help="Track body metrics — weight, sleep, mood — and see the trend",
    invoke_without_command=True,
    no_args_is_help=False,
)

#: Re-exported for readability at the two call sites below. The value lives in
#: body_metrics so the CLI and the Telegram card cannot disagree about when the
#: line appears. It is a threshold for SAYING SOMETHING NEUTRAL, never for
#: interpreting anything.
_FAST_LOSS_KG_PER_WEEK = bm.FAST_LOSS_KG_PER_WEEK


def _resolve(space: str | None) -> Path:
    return bm.metrics_path(space)


def _now() -> datetime:
    """The local wall clock — one seam, so tests can pin the cadence rules' "now"."""
    return datetime.now()


def _today(day: str | None) -> str:
    if not day:
        return _now().date().isoformat()
    try:
        return datetime.strptime(day, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise typer.BadParameter(f"--date must be YYYY-MM-DD, got {day!r}") from exc


def _clinician_line(trend: float | None) -> str | None:
    """One neutral sentence when the trend is fast. Never an interpretation."""
    if trend is None or trend > -_FAST_LOSS_KG_PER_WEEK:
        return None
    return (
        f"Down {abs(trend):.1f} kg in a week — a fast rate. Worth mentioning at your "
        "next appointment; not something to act on here."
    )


@body_app.callback(invoke_without_command=True)
def _body_default(ctx: typer.Context) -> None:
    """Show today's record when called with no subcommand."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(body_today)


@body_app.command("log")
def body_log(
    weight: str | None = typer.Option(None, "--weight", "-w", help="Weight in kg"),
    sleep: float | None = typer.Option(None, "--sleep", help="Hours slept"),
    mood: int | None = typer.Option(None, "--mood", help="Mood, 1-10"),
    steps: int | None = typer.Option(None, "--steps", help="Steps for the day"),
    note: str = typer.Option("", "--note", "-n", help="Free-text note for the day"),
    day: str | None = typer.Option(None, "--date", help="YYYY-MM-DD (default: today)"),
    space: str | None = typer.Option(None, "--space", help="Space or metrics.csv path"),
    force: bool = typer.Option(
        False, "--force", help="Record a weight even if it looks implausible"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Record one or more measurements for a day."""
    path = _resolve(space)
    when = _today(day)

    values: dict[str, str] = {}
    if weight is not None:
        try:
            parsed = bm.parse_weight(weight)
        except bm.WeightParseError as exc:
            if as_json:
                ch.emit_json({"ok": False, "error": str(exc)})
            else:
                ch.error(str(exc))
            raise typer.Exit(1) from exc
        last = bm.latest(path)
        if not force and bm.is_implausible_jump(parsed, last[1] if last else None):
            msg = (
                f"{parsed:g} kg is more than {bm.IMPLAUSIBLE_JUMP_KG:g} kg from your "
                f"last reading ({last[1]:g} kg on {last[0]}). Nothing was recorded — "
                "re-run with --force if it is right."
            )
            if as_json:
                ch.emit_json({"ok": False, "error": msg, "needs_confirmation": True})
            else:
                ch.warning(msg)
            raise typer.Exit(1)
        values["weight_kg"] = f"{parsed:g}"
    if sleep is not None:
        values["sleep_hours"] = f"{sleep:g}"
    if mood is not None:
        if not 1 <= mood <= 10:
            raise typer.BadParameter("--mood must be between 1 and 10")
        values["mood_1_10"] = str(mood)
    if steps is not None:
        values["steps"] = str(steps)
    if note:
        values["notes"] = note

    if not values:
        if as_json:
            ch.emit_json({"ok": False, "error": "nothing to log"})
        else:
            ch.warning("Nothing to log — pass --weight, --sleep, --mood, --steps or --note.")
        raise typer.Exit(1)

    try:
        previous = bm.upsert(path, when, values)
    except bm.MetricsReadError as exc:
        if as_json:
            ch.emit_json({"ok": False, "error": str(exc)})
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc

    # A weight logged here answers the morning's Telegram question too. Leaving
    # that prompt pending keeps its force_reply box re-arming in the client.
    cleared = (
        _dismiss_pending_weigh(path, when, float(values["weight_kg"]))
        if "weight_kg" in values
        else 0
    )

    if as_json:
        ch.emit_json(
            {
                "ok": True,
                "date": when,
                "path": str(path),
                "recorded": values,
                "previous": previous,
                "prompts_cleared": cleared,
            }
        )
        return

    ch.success(f"Recorded for {when}: " + ", ".join(f"{k}={v}" for k, v in values.items()))
    replaced = {k: v for k, v in previous.items() if v}
    if replaced:
        ch.dim("  replaced: " + ", ".join(f"{k}={v}" for k, v in replaced.items()))
    if cleared:
        ch.dim("  cleared the pending weigh-in question in Telegram")
    ch.dim(f"  {path}")


def _dismiss_pending_weigh(path: Path, day: str, value: float) -> int:
    """Clear (and delete in Telegram) any weigh prompt for *day* that writes into *path*.

    Best-effort and never raises: the weight is already recorded, and a failure
    here must not turn that into an error. Returns how many prompts were cleared.

    Mirrors the ``/weigh`` handler: delete first (the only thing that disarms the
    ``force_reply`` box), and when Telegram refuses — a prompt older than 48 h, a
    transient API failure — rewrite it in place instead. A prompt that could be
    neither deleted nor rewritten is put back as pending (so a later answer or run
    can still settle it) and is not counted as cleared.
    """
    try:
        taken = [
            (chat, prompt)
            for chat in bm.chats_for_path(path)
            if (prompt := bm.take_weigh_prompt(chat, day)) is not None
        ]
    except Exception:  # noqa: BLE001
        return 0
    if not taken:
        return 0

    def _restore(chat: int, prompt_day: str, message_id: int) -> None:
        try:
            bm.set_prompt(chat, "weigh", prompt_day, message_id)
        except Exception:  # noqa: BLE001 — best-effort, the weight is recorded
            pass

    try:
        from navig.telegram.api import _api_call, _load_telegram_token

        token = _load_telegram_token()
    except Exception:  # noqa: BLE001 — no token: nothing was dismissed, keep the state
        for chat, (prompt_day, message_id) in taken:
            _restore(chat, prompt_day, message_id)
        return 0
    cleared = 0
    for chat, (prompt_day, message_id) in taken:
        try:
            _api_call(token, "deleteMessage", {"chat_id": chat, "message_id": message_id})
            cleared += 1
            continue
        except Exception:  # noqa: BLE001 — older than 48 h, or a transient failure
            pass
        try:
            from navig.telegram import body_actions as ba

            _api_call(
                token,
                "editMessageText",
                {
                    "chat_id": chat,
                    "message_id": message_id,
                    "text": ba.settled_text(path, day, value),
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": []},
                },
            )
            cleared += 1
        except Exception:  # noqa: BLE001 — neither delete nor edit landed
            _restore(chat, prompt_day, message_id)
    return cleared


@body_app.command("today")
def body_today(
    day: str | None = typer.Option(None, "--date", help="YYYY-MM-DD (default: today)"),
    space: str | None = typer.Option(None, "--space", help="Space or metrics.csv path"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Show what is recorded for a day, and where the week stands."""
    path = _resolve(space)
    when = _today(day)
    try:
        fieldnames, rows = bm.read_metrics(path)
    except bm.MetricsReadError as exc:
        if as_json:
            ch.emit_json({"ok": False, "error": str(exc)})
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc

    row = next((r for r in rows if r.get("date") == when), {})
    summary = bm.summarize(path, ending=date.fromisoformat(when))

    if as_json:
        ch.emit_json({"ok": True, "date": when, "row": row, "week": summary})
        return

    if not path.exists():
        ch.warning(f"No metrics file yet at {path}")
        ch.dim("  Start with: navig body log --weight 87.4")
        return

    table = ch.create_table(
        title=f"Body — {when}",
        columns=[
            {"name": "Metric", "style": "cyan"},
            {"name": "Value", "justify": "right"},
        ],
    )
    labels = {
        "weight_kg": "Weight (kg)",
        "sleep_hours": "Sleep (h)",
        "mood_1_10": "Mood (1-10)",
        "steps": "Steps",
        "body_fat_pct": "Body fat (%)",
        "resting_hr": "Resting HR",
        "hrv": "HRV",
    }
    any_value = False
    for key, label in labels.items():
        if key not in fieldnames:
            continue
        value = (row.get(key) or "").strip()
        table.add_row(label, value if value else "[dim]—[/dim]")
        any_value = any_value or bool(value)
    ch.print_table(table)

    if (row.get("notes") or "").strip():
        ch.console.print(f"[dim]note:[/dim] {row['notes']}")

    if not any_value:
        ch.dim(f"Nothing recorded for {when} yet — navig body log --weight <kg>")

    _print_week(summary)


def _print_week(summary: dict) -> None:
    """The 7-day view every surface ends with."""
    avg, trend = summary.get("average"), summary.get("trend")
    recorded, days = summary.get("recorded"), summary.get("days")
    if avg is None:
        ch.dim(f"7-day average: not enough recorded ({recorded}/{days} days)")
        return
    if trend is None:
        arrow = "[dim]— no prior week[/dim]"
    elif trend < 0:
        arrow = f"[green]{trend:+.1f} kg[/green]"
    elif trend > 0:
        arrow = f"[yellow]{trend:+.1f} kg[/yellow]"
    else:
        arrow = "[dim]±0.0 kg[/dim]"
    spark = summary.get("sparkline") or ""
    ch.console.print(
        f"7-day average: [bold]{avg:g} kg[/bold]  {arrow}  {spark}  "
        f"[dim]logged {recorded}/{days}[/dim]"
    )
    line = _clinician_line(trend)
    if line:
        ch.console.print(f"[yellow]⚠[/yellow]  {line}")


@body_app.command("trend")
def body_trend(
    days: int = typer.Option(7, "--days", "-d", help="Window size in days"),
    field: str = typer.Option("weight_kg", "--field", help="Which column to trend"),
    space: str | None = typer.Option(None, "--space", help="Space or metrics.csv path"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Show the moving average and the change against the previous window."""
    path = _resolve(space)
    try:
        summary = bm.summarize(path, field=field, days=days)
    except bm.MetricsReadError as exc:
        if as_json:
            ch.emit_json({"ok": False, "error": str(exc)})
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc

    if as_json:
        ch.emit_json({"ok": True, **summary})
        return

    points = summary.get("points") or []
    if not points:
        ch.warning(f"No {field} recorded in the last {days} days.")
        ch.dim(f"  {path}")
        return

    table = ch.create_table(
        title=f"{field} — last {days} days",
        columns=[
            {"name": "Date", "style": "cyan", "justify": "left"},
            {"name": "Value", "justify": "right"},
        ],
    )
    for point in points:
        table.add_row(point["date"], f"{point['value']:g}")
    ch.print_table(table)
    _print_week(summary)


@body_app.command("export")
def body_export(
    days: int = typer.Option(90, "--days", "-d", help="How far back to export"),
    space: str | None = typer.Option(None, "--space", help="Space or metrics.csv path"),
    out: str | None = typer.Option(None, "--out", help="Destination file"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Write a dated summary to the space's out/ — what an appointment needs.

    ``ops/README.md`` already tells you to do this by hand before a lab or a
    doctor's visit. This is that step, with the numbers already in it.
    """
    path = _resolve(space)
    try:
        summary = bm.summarize(path, days=days)
    except bm.MetricsReadError as exc:
        if as_json:
            ch.emit_json({"ok": False, "error": str(exc)})
        else:
            ch.error(str(exc))
        raise typer.Exit(1) from exc

    today = date.today().isoformat()
    destination = resolve_user_path(out) if out else path.parent / "out" / f"body-{today}.md"

    points = summary.get("points") or []
    lines = [
        f"# Body metrics — {today}",
        "",
        f"Window: last {days} days · {summary['recorded']} of {days} days recorded",
        "",
        # `— kg` is not a unit-less unknown, it is a nonsense measurement, and this
        # document is read at an appointment. An absent number prints as "—" with
        # no unit; a present one uses :g so 123 does not become 123.0 in the
        # header while the table below says 123.
        f"- Latest weight: "
        + (f"**{summary['latest']:g} kg**" if summary["latest"] is not None else "—")
        + (f" ({summary['latest_date']})" if summary["latest_date"] else ""),
        f"- {days}-day average: "
        + (f"**{summary['average']:g} kg**" if summary["average"] is not None else "—"),
        f"- Change vs previous window: "
        + (
            f"**{summary['trend']:+g} kg**"
            if summary["trend"] is not None
            # `trend` is None when EITHER window is empty — say which one, so an
            # empty current window is not reported as a missing earlier one.
            else "— *(no readings in this window to compare)*"
            if summary["average"] is None
            else "— *(no earlier window to compare against)*"
        ),
        "",
        "| Date | Weight (kg) |",
        "|---|---|",
    ]
    lines += [f"| {p['date']} | {p['value']:g} |" for p in points]
    line = _clinician_line(summary.get("trend"))
    if line:
        lines += ["", f"> {line}"]
    lines += ["", "_Recorded by `navig body`. Not a medical document._", ""]

    from navig.core.yaml_io import atomic_write_text

    atomic_write_text(destination, "\n".join(lines), encoding="utf-8")

    if as_json:
        ch.emit_json({"ok": True, "path": str(destination), "days": days, **summary})
        return
    ch.success(f"Exported {summary['recorded']} day(s) to {destination}")


@body_app.command("checkin")
def body_checkin(
    send: bool = typer.Option(False, "--send", help="Send it to Telegram"),
    weekly: bool = typer.Option(
        False, "--weekly", help="The Sunday card (trend, mood, sleep, treatment)"
    ),
    chat_id: int | None = typer.Option(None, "--chat-id", help="Telegram chat to send to"),
    day: str | None = typer.Option(None, "--date", help="Card for another day"),
    space: str | None = typer.Option(None, "--space", help="Space or metrics.csv path"),
    force: bool = typer.Option(
        False, "--force", help="Send the weigh-in even if the cadence says skip"
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Preview — or send to Telegram — the weigh-in prompt or the weekly card.

    Two shapes, because two questions:

      navig body checkin                    # preview the morning weigh-in
      navig body checkin --send             # ask for today's weight
      navig body checkin --weekly --send    # the Sunday trend + check-in card

    Deliver on a schedule by pointing cron jobs at this command:
      navig body checkin --send --space <space>            # 08:10 daily
      navig body checkin --weekly --send --space <space>   # 18:45 Sunday

    The scheduled weigh-in follows `navig body cadence`: never twice a day, not
    when you already weighed within the cadence, only on the chosen weekdays, and
    not after the latest hour (so a daemon restarted at dinner does not ask).
    """
    from navig.telegram import chat_tidy

    chat_tidy.mark_routine("body")  # what this sends is today's; tidied away tomorrow
    from navig.telegram import body_actions

    path = _resolve(space)
    when = _today(day)

    # The SENDING path only. This process is not the gateway — cron shells out to
    # `navig body checkin --send`, which builds the card and calls sendMessage
    # directly — so the extension gate has to be applied here too, or "off" would
    # still write to the operator every morning. Preview stays allowed: reading
    # your own record in your own terminal is not a bot surface.
    if send:
        from navig.gateway.channels.telegram_extensions import is_enabled

        if not is_enabled("health"):
            if as_json:
                ch.emit_json({"ok": True, "sent": False, "skipped": "extension_off"})
                return
            ch.warning(
                "Nothing sent — the Health extension is off.",
                "Turn it on with /extensions in Telegram, or: "
                "navig telegram extensions enable health",
            )
            return

    target: int | None = None
    if send:
        target = chat_id or _default_chat_id()
        if not target:
            if as_json:
                ch.emit_json({"ok": False, "error": "no Telegram chat id"})
            else:
                ch.error("No Telegram chat id.", "Set telegram.allowed_users or pass --chat-id.")
            raise typer.Exit(1)

    # The cadence gate — the SCHEDULED weigh-in only. The weekly card has its own
    # cron line, and the interactive `/weigh` never comes through here.
    if send and not weekly and not force:
        reason = _weigh_skip_reason(int(target or 0), path, when)
        if reason is not None:
            code, text_reason = reason
            if as_json:
                ch.emit_json(
                    {
                        "ok": True,
                        "sent": False,
                        "skipped": code,
                        "reason": text_reason,
                        "date": when,
                    }
                )
            else:
                ch.info(f"Weigh-in skipped: {text_reason}.")
                ch.dim("  Cadence: navig body cadence · send anyway: --force")
            return

    if weekly:
        text, markup = body_actions.build_weekly_card(path, when)
    else:
        text, markup = body_actions.build_weigh_prompt(path, when)

    if not send:
        if as_json:
            ch.emit_json({"ok": True, "sent": False, "text": text, "reply_markup": markup})
            return
        plain = text
        for tag in ("<b>", "</b>", "<i>", "</i>", "<code>", "</code>"):
            plain = plain.replace(tag, "")
        ch.console.print(plain)
        for row in markup.get("inline_keyboard", []):
            ch.console.print("  " + "   ".join(b["text"] for b in row))
        ch.dim(f"\n{path}")
        ch.dim("Send it with: navig body checkin --send")
        return

    send_to = int(target or 0)  # resolved (and non-zero) above for every --send
    from navig.notify.publish import publish_sync, split_title
    from navig.telegram.api import _api_call, _load_telegram_token

    # Claimed BEFORE the send, after every slow import: a run the scheduler kills
    # at its timeout once Telegram has accepted the message must still block the
    # retry five minutes later. Measured: a cold start took 64 s against a 60 s
    # timeout, and the retry asked a second time.
    if not weekly:
        bm.mark_weigh_asked(send_to, when)

    box: dict[str, Any] = {}

    def _send_card() -> bool:
        try:
            box["result"] = _api_call(
                _load_telegram_token(),
                "sendMessage",
                {
                    "chat_id": send_to,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": markup,
                },
            )
        except Exception as exc:
            box["error"] = exc
            raise
        return True

    # Recorded in the Feed first; Telegram only while this type is on, not paused and
    # the master switch is on (NAVIG OS → Settings → Notifications).
    type_key = "weekly_checkin" if weekly else "weigh_in"
    title, body = split_title(text)
    outcome = publish_sync(
        type_key,
        title or ("Weekly check-in" if weekly else "Weigh-in"),
        body,
        telegram=_send_card,
        links=[{"label": "Open Health", "app": "health"}],
        data={"day": when},
    )
    exc = box.get("error")
    if exc is None and "result" not in box:
        if as_json:
            ch.emit_json(
                {
                    "ok": True,
                    "sent": False,
                    "skipped": "telegram_off",
                    "type": type_key,
                    "feed_id": outcome.get("feed_id"),
                    "date": when,
                }
            )
            return
        ch.info("Filed in NAVIG OS only: Telegram is off or paused for this message.")
        ch.dim("  Change it in NAVIG OS, Settings, Notifications.")
        return
    if exc is not None:
        if not weekly:
            try:
                bm.unmark_weigh_asked(send_to, when)
            except Exception:  # noqa: BLE001
                pass
        if as_json:
            ch.emit_json({"ok": False, "error": f"could not send: {exc}"})
        else:
            ch.error("Could not send the check-in.", str(exc))
        raise typer.Exit(1) from exc

    message_id = ((box["result"] or {}).get("result") or {}).get("message_id")

    # Sent from HERE, answered by the GATEWAY — a different process whose active
    # space is very likely something else. Record which metrics.csv this chat's
    # answers write into, and which message a typed reply must be a reply to.
    bm.remember_target(send_to, path, message_id=message_id, day=when)
    if not weekly:
        bm.set_prompt(send_to, "weigh", when, message_id)

    if as_json:
        ch.emit_json(
            {
                "ok": True,
                "sent": True,
                "kind": "weekly" if weekly else "weigh",
                "chat_id": send_to,
                "message_id": message_id,
                "date": when,
            }
        )
        return
    ch.success(f"{'Weekly card' if weekly else 'Weigh-in'} sent to {target}.")
    ch.dim(f"{path}")


def _weigh_skip_reason(chat: int, path: Path, when: str) -> tuple[str, str] | None:
    """Apply the cadence rules (``navig.spaces.weigh_cadence``) for one scheduled run."""
    from navig.spaces import weigh_cadence as wc

    day = date.fromisoformat(when)
    try:
        last = bm.last_weighed(path, on_or_before=day)
    except bm.MetricsReadError:
        last = None  # unreadable record: ask rather than go silent
    return wc.skip_reason(
        wc.load_settings(),
        day=day,
        now=_now(),
        last_weighed=last,
        asked_on=bm.weigh_asked_on(chat),
    )


def _fail(message: str, as_json: bool) -> NoReturn:
    if as_json:
        ch.emit_json({"ok": False, "error": message})
    else:
        ch.error(message)
    raise typer.Exit(1)


@body_app.command("cadence")
def body_cadence(
    every: int | None = typer.Option(
        None, "--every", help="Ask at most every N days (1-30; 1 = daily)"
    ),
    weekdays: str | None = typer.Option(
        None,
        "--weekdays",
        "--days",
        help="Only on these days, e.g. mon,thu ('any' clears it)",
    ),
    latest_hour: int | None = typer.Option(
        None,
        "--latest-hour",
        help="Do not ask from this local hour on (1-24; 24 = any time)",
    ),
    enabled: bool | None = typer.Option(
        None, "--on/--off", help="Turn the scheduled weigh-in on or off"
    ),
    space: str | None = typer.Option(None, "--space", help="Space or metrics.csv path"),
    chat_id: int | None = typer.Option(None, "--chat-id", help="Telegram chat to report on"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output"),
) -> None:
    """Show — or set — how often the scheduled weigh-in asks.

    navig body cadence                                   # what is set, and when next
    navig body cadence --every 3 --latest-hour 12        # every 3 days, before noon
    navig body cadence --days mon,thu                    # only Mondays and Thursdays
    navig body cadence --off                             # stop asking (/weigh still works)
    """
    from navig.spaces import weigh_cadence as wc

    updates: dict[str, object] = {}
    if every is not None:
        if not wc.MIN_EVERY_DAYS <= every <= wc.MAX_EVERY_DAYS:
            _fail(
                f"--every must be between {wc.MIN_EVERY_DAYS} and {wc.MAX_EVERY_DAYS} "
                f"days, got {every}",
                as_json,
            )
        updates["every_days"] = every
    if weekdays is not None:
        try:
            parsed = wc.parse_weekdays(weekdays)
        except ValueError as exc:
            _fail(f"--weekdays: {exc}", as_json)
        updates["weekdays"] = [wc.WEEKDAY_NAMES[i] for i in parsed]
    if latest_hour is not None:
        if not wc.MIN_LATEST_HOUR <= latest_hour <= wc.MAX_LATEST_HOUR:
            _fail(
                f"--latest-hour must be between {wc.MIN_LATEST_HOUR} and "
                f"{wc.MAX_LATEST_HOUR}, got {latest_hour}",
                as_json,
            )
        updates["latest_hour"] = latest_hour
    if enabled is not None:
        updates["enabled"] = enabled

    if updates:
        try:
            wc.save_settings(updates)
        except Exception as exc:  # noqa: BLE001
            _fail(f"could not save the cadence: {exc}", as_json)

    settings = wc.load_settings()
    path = _resolve(space)
    now = _now()
    try:
        last = bm.last_weighed(path, on_or_before=now.date())
    except bm.MetricsReadError:
        last = None
    chat = chat_id or _default_chat_id()
    asked = bm.weigh_asked_on(int(chat)) if chat else None
    nxt = wc.next_eligible(settings, now=now, last_weighed=last, asked_on=asked)

    if as_json:
        ch.emit_json(
            {
                "ok": True,
                "changed": sorted(updates),
                **settings.as_dict(),
                "last_weighed": last.isoformat() if last else None,
                "asked_on": asked,
                "next_eligible": nxt.isoformat() if nxt else None,
            }
        )
        return

    if updates:
        ch.success("Weigh-in cadence saved.")
    table = ch.create_table(
        title="Weigh-in cadence",
        columns=[
            {"name": "Setting", "style": "cyan"},
            {"name": "Value"},
        ],
    )
    table.add_row(
        "Scheduled weigh-in",
        "[green]● on[/green]" if settings.enabled else "[dim]○ off[/dim]",
    )
    table.add_row(
        "Every",
        "day" if settings.every_days == 1 else f"{settings.every_days} days",
    )
    table.add_row("Weekdays", ", ".join(settings.weekday_names()) or "any")
    table.add_row(
        "Ask before",
        "any time" if settings.latest_hour >= 24 else f"{settings.latest_hour:02d}:00",
    )
    table.add_row("Last weighed", last.isoformat() if last else "[dim]—[/dim]")
    table.add_row("Last asked", asked or "[dim]—[/dim]")
    table.add_row(
        "Next eligible",
        nxt.isoformat() if nxt else "[dim]— (off)[/dim]",
    )
    ch.print_table(table)
    ch.dim(
        "Change it: navig body cadence --every 3 --days mon,thu --latest-hour 12 "
        "· /weigh in Telegram always works"
    )


def _default_chat_id() -> int | None:
    """First allowed Telegram user, the same rule `navig habit` uses."""
    try:
        from navig.config import get_config_manager

        allowed = get_config_manager().get("telegram.allowed_users", default=[]) or []
        return int(allowed[0]) if allowed else None
    except Exception:  # noqa: BLE001
        return None


# ── medicine inventory (navig body meds) ──────────────────────────────────────

meds_app = typer.Typer(
    name="meds",
    help=f"Medicine inventory — what is at home and when it expires. {mi.DISCLAIMER}",
    no_args_is_help=True,
)
body_app.add_typer(meds_app, name="meds")

_SPACE_HELP = "Space name, folder or inventory.json path"
_JSON_HELP = "Machine-readable output"


@contextmanager
def _meds_errors(as_json: bool) -> Iterator[None]:
    try:
        yield
    except (mi.InventoryError, OSError) as exc:
        _fail(str(exc) if as_json else escape(str(exc)), as_json)


def _load_meds(space: str | None, as_json: bool) -> tuple[Path, list[dict[str, Any]]]:
    with _meds_errors(as_json):
        path = mi.inventory_path(space)
        return path, mi.read_inventory(path)


def _meds_name(item: dict[str, Any]) -> str:
    name = item.get("brand") or item.get("ingredient") or item.get("id") or "?"
    ingredient = item.get("ingredient")
    sub = " ".join(
        str(part)
        for part in (ingredient if ingredient != item.get("brand") else "", item.get("strength"))
        if part
    )
    text = f"{name} ({sub})" if sub else str(name)
    return escape(text + (" [example]" if item.get("example") else ""))


def _meds_badge(status: dict[str, Any]) -> str:
    state, days = status["state"], status["days"]
    if state == "expired":
        return f"[red]✗ expired {abs(days)}d ago[/red]"
    if state == "soon":
        when = f"expires in {days}d" if days else "expires today"
        return f"[yellow]● {when}[/yellow]"
    if state == "ok":
        return f"[green]● ok, {days}d left[/green]"
    return "[dim]○ no expiry date[/dim]"


def _meds_stock(item: dict[str, Any]) -> str:
    quantity = item.get("quantity")
    if quantity is None:
        return "[dim]—[/dim]"
    return escape(f"{quantity} {item.get('unit') or ''}".strip())


def _meds_label(item: dict[str, Any]) -> str:
    """The recorded label text, verbatim."""
    lines = []
    if uses := mi.as_list(item.get("for")):
        lines.append(f"[cyan]for[/cyan] {escape(', '.join(uses))}")
    if item.get("dose"):
        lines.append(f"[cyan]label dose[/cyan] {escape(str(item['dose']))}")
    if warnings := mi.as_list(item.get("warnings")):
        lines.append(f"[red]warn[/red] {escape('; '.join(warnings))}")
    if item.get("rx"):
        lines.append("[yellow]prescription[/yellow]")
    if item.get("location"):
        lines.append(f"[cyan]at[/cyan] {escape(str(item['location']))}")
    return "\n".join(lines)


def _meds_table(rows: list[tuple[dict, dict]], *, detailed: bool = False) -> None:
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Name", no_wrap=True, max_width=32)
    table.add_column("Expiry", no_wrap=True)
    table.add_column("Stock", no_wrap=True)
    if detailed:
        table.add_column("Label")
    else:
        table.add_column("Location", no_wrap=True, max_width=18)
        table.add_column("For")
    for item, status in rows:
        cells = [
            escape(str(item.get("id") or "")),
            _meds_name(item),
            _meds_badge(status),
            _meds_stock(item),
        ]
        if detailed:
            cells.append(_meds_label(item))
        else:
            cells.append(escape(str(item.get("location") or "")))
            cells.append(escape(", ".join(mi.as_list(item.get("for")))))
        table.add_row(*cells)
    ch.console.print(table)


def _meds_json_rows(rows: list[tuple[dict, dict]]) -> list[dict[str, Any]]:
    return [{"item": item, "status": status} for item, status in rows]


@meds_app.command("list")
def meds_list(
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """List everything, soonest to expire first."""
    path, items = _load_meds(space, as_json)
    rows = mi.by_expiry(items)
    if as_json:
        ch.emit_json({"ok": True, "path": str(path), "items": _meds_json_rows(rows)})
        return
    if not rows:
        ch.warning(f"The inventory is empty: {escape(str(path))}")
        ch.dim("  Add one with: navig body meds add --name <brand> --for <symptoms>")
        return
    _meds_table(rows)
    ch.dim(f"{len(rows)} item(s) · details: navig body meds info <id>")


meds_app.command("ls", hidden=True)(meds_list)


@meds_app.command("find")
def meds_find(
    query: list[str] = typer.Argument(..., help="A name or a symptom"),
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Search by name or symptom. Expired matches are listed apart."""
    text = " ".join(query)
    path, items = _load_meds(space, as_json)
    synonyms, problem = mi.load_synonyms(path)
    results = mi.search(items, text, synonyms=synonyms)
    usable = [r for r in results if r["status"]["state"] != "expired"]
    expired = [r for r in results if r["status"]["state"] == "expired"]

    if as_json:
        ch.emit_json(
            {
                "ok": True,
                "path": str(path),
                "query": text,
                "matches": usable,
                "expired": expired,
                "warning": problem,
                "disclaimer": mi.DISCLAIMER,
            }
        )
        return

    if problem:
        ch.warning(escape(problem))
    if not results:
        ch.warning(f'Nothing in your inventory matches "{escape(text)}".')
        ch.dim(f"  {escape(str(path))}")
    elif usable:
        ch.console.print(f'For "{escape(text)}" you have:')
        _meds_table([(r["item"], r["status"]) for r in usable], detailed=True)
    else:
        ch.warning("Everything that matches is EXPIRED — replace it before use.")
    if expired:
        ch.console.print("[red]Expired matches (do not use, replace these):[/red]")
        _meds_table([(r["item"], r["status"]) for r in expired], detailed=True)
    ch.dim(mi.DISCLAIMER)


meds_app.command("search", hidden=True)(meds_find)


@meds_app.command("info")
def meds_info(
    item_id: str = typer.Argument(..., metavar="ID"),
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Show everything recorded for one medicine."""
    path, items = _load_meds(space, as_json)
    with _meds_errors(as_json):
        item = mi.get_item(items, item_id)
    status = mi.expiry_status(item)
    if as_json:
        ch.emit_json(
            {
                "ok": True,
                "path": str(path),
                "item": item,
                "status": status,
                "disclaimer": mi.DISCLAIMER,
            }
        )
        return

    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("Field", style="cyan", no_wrap=True)
    table.add_column("Value")
    table.add_row("name", _meds_name(item))
    table.add_row("status", _meds_badge(status))
    for key, value in item.items():
        if value in ("", None, [], False):
            continue
        label = "label dose" if key == "dose" else key
        shown = "; ".join(mi.as_list(value)) if isinstance(value, list) else str(value)
        table.add_row(escape(label), escape(shown))
    ch.console.print(table)
    ch.dim(mi.DISCLAIMER)


@meds_app.command("expiring")
def meds_expiring(
    days: int = typer.Option(mi.SOON_DAYS, "--days", "-d", min=0, help="Look this far ahead"),
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Show what has expired or is about to."""
    path, items = _load_meds(space, as_json)
    rows = mi.expiring(items, days)
    if as_json:
        ch.emit_json(
            {"ok": True, "path": str(path), "days": days, "items": _meds_json_rows(rows)}
        )
        return
    if not rows:
        ch.success(f"Nothing expired or expiring within {days} days.")
        ch.dim(f"  {escape(str(path))}")
        return
    _meds_table(rows)
    ch.dim(f"{len(rows)} item(s) need attention · remove one: navig body meds remove <id>")


@meds_app.command("stats")
def meds_stats(
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Count entries by expiry state."""
    path, items = _load_meds(space, as_json)
    totals = mi.counts(items)
    if as_json:
        ch.emit_json({"ok": True, "path": str(path), "total": len(items), **totals})
        return
    table = Table(box=None, show_header=True, padding=(0, 2))
    table.add_column("State", no_wrap=True)
    table.add_column("Items", justify="right", no_wrap=True)
    table.add_row("[green]● ok[/green]", str(totals["ok"]))
    table.add_row(f"[yellow]● expiring within {mi.SOON_DAYS}d[/yellow]", str(totals["soon"]))
    table.add_row("[red]✗ expired[/red]", str(totals["expired"]))
    table.add_row("[dim]○ no expiry date[/dim]", str(totals["unknown"]))
    table.add_row("total", str(len(items)))
    ch.console.print(table)
    ch.dim("See what needs attention: navig body meds expiring")


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


@meds_app.command("add")
def meds_add(
    brand: str = typer.Option("", "--name", "--brand", help="Brand name"),
    ingredient: str = typer.Option("", "--ingredient", "--active", help="Active ingredient"),
    strength: str = typer.Option("", "--strength", help="Strength as on the box"),
    form: str = typer.Option("", "--form", help="Tablet, syrup, spray, ..."),
    uses: str = typer.Option("", "--for", help="Comma-separated symptoms it is for"),
    dose: str = typer.Option("", "--dose", help="Dose text copied from the label"),
    expiry: str = typer.Option("", "--expiry", help="YYYY, YYYY-MM or YYYY-MM-DD"),
    qty: float | None = typer.Option(None, "--qty", help="Units in stock"),
    unit: str = typer.Option("", "--unit", help="What is counted, e.g. tablets"),
    location: str = typer.Option("", "--location", "--loc", help="Where it is kept"),
    rx: bool = typer.Option(False, "--rx", help="Prescription medicine"),
    warn: str = typer.Option("", "--warn", help="Comma-separated warnings"),
    photo: str = typer.Option("", "--photo", help="Label photo path"),
    notes: str = typer.Option("", "--notes", help="Free-text notes"),
    item_id: str | None = typer.Option(None, "--id", help="Set the id yourself"),
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Add a medicine."""
    fields = {
        "brand": brand,
        "ingredient": ingredient,
        "form": form,
        "strength": strength,
        "for": _split(uses),
        "dose": dose,
        "expiry": expiry,
        "quantity": qty,
        "unit": unit,
        "location": location,
        "rx": rx,
        "warnings": _split(warn),
        "photo": photo,
        "notes": notes,
    }
    with _meds_errors(as_json):
        path = mi.inventory_path(space)
        item = mi.add_item(path, fields, item_id)
    if as_json:
        ch.emit_json({"ok": True, "path": str(path), "item": item})
        return
    ch.success(f"Added {escape(item['id'])}.")
    ch.dim(f"  {escape(str(path))}")


@meds_app.command("use")
def meds_use(
    item_id: str = typer.Argument(..., metavar="ID"),
    qty: float = typer.Option(1, "--qty", help="How many to take off the stock"),
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Take from the stock of one medicine."""
    with _meds_errors(as_json):
        path = mi.inventory_path(space)
        item = mi.use_item(path, item_id, qty)
    if as_json:
        ch.emit_json({"ok": True, "path": str(path), "item": item})
        return
    ch.success(f"{escape(item_id)}: {item['quantity']} left.")


@meds_app.command("remove")
def meds_remove(
    item_id: str = typer.Argument(..., metavar="ID"),
    space: str | None = typer.Option(None, "--space", help=_SPACE_HELP),
    as_json: bool = typer.Option(False, "--json", help=_JSON_HELP),
) -> None:
    """Delete an entry."""
    with _meds_errors(as_json):
        path = mi.inventory_path(space)
        removed = mi.remove_item(path, item_id)
    if as_json:
        ch.emit_json({"ok": True, "path": str(path), "removed": removed})
        return
    ch.success(f"Removed {escape(item_id)}.")


meds_app.command("rm", hidden=True)(meds_remove)
