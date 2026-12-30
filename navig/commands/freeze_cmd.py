"""``navig system freeze capture`` and ``arm``."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

from navig import console_helper as ch

freeze_app = typer.Typer(help="Diagnose hard freezes and unexpected shutdowns (Windows).",
                         no_args_is_help=True)


def _need_windows() -> None:
    if sys.platform != "win32":
        ch.error("navig system freeze works on Windows only")
        raise typer.Exit(1)


@freeze_app.command("capture")
def capture_cmd(
    out: str = typer.Option(None, "--out", help="Report folder (default: navig reports)."),
    sensor_logs: str = typer.Option(None, "--sensor-logs", help="Folder with sensor CSV logs."),
    on_boot: bool = typer.Option(
        False, "--on-boot", help="Only if this boot followed an unclean shutdown, once."
    ),
    json_out: bool = typer.Option(False, "--json", help="Machine-readable output."),
) -> None:
    """Write a report of shutdowns, hardware errors, dumps and recent system errors."""
    _need_windows()
    from navig.platform import freeze
    from navig.platform.paths import resolve_user_path

    folder = Path(resolve_user_path(out)) if out else freeze.default_report_dir()
    try:
        report = freeze.capture(folder, sensor_logs=sensor_logs, on_boot=on_boot)
    except (freeze.FreezeError, OSError) as exc:
        ch.error(f"capture failed: {exc}")
        raise typer.Exit(1) from exc
    if json_out:
        typer.echo(json.dumps({"report": report}))
    elif report:
        ch.success(f"Freeze report written: {report}")
    else:
        ch.info("this boot was clean - nothing to capture")


@freeze_app.command("arm")
def arm_cmd(
    apply: bool = typer.Option(False, "--apply", help="Change Windows settings (default: preview)."),
    undo: bool = typer.Option(False, "--undo", help="Remove what arm added."),
    sensor_logs: str = typer.Option(None, "--sensor-logs", help="Folder with sensor CSV logs."),
    show_script: bool = typer.Option(False, "--show-script", help="Print the exact PowerShell."),
) -> None:
    """Make the next hard freeze diagnosable: keyboard crash dump plus capture at boot."""
    _need_windows()
    from navig.platform import freeze

    script = freeze.disarm_script() if undo else freeze.arm_script(sensor_logs)
    if show_script:
        typer.echo(script)
        return
    if not apply:
        verb = "remove" if undo else "set"
        ch.info(f"would {verb}: CrashOnCtrlScroll=1 for the kbdhid and i8042prt keyboard drivers")
        ch.info(f"would {'delete' if undo else 'register'} the SYSTEM task {freeze.TASK_NAME} "
                f"(script and reports in {freeze.program_data_dir()})")
        ch.info("preview only - add --apply from an elevated shell (--show-script for the code)")
        return
    try:
        freeze.run_elevated_script(script)
    except (freeze.FreezeError, OSError) as exc:
        ch.error(str(exc))
        raise typer.Exit(1) from exc
    if undo:
        ch.success("Freeze forensics removed (restart to drop the keyboard setting)")
    else:
        ch.success("Armed. After a restart, during a freeze hold RIGHT Ctrl and press "
                   "Scroll Lock twice to force a crash dump.")
