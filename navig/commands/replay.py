"""navig replay — replay recorded command sessions."""
import typer

from navig.console_helper import get_console

app = typer.Typer(help="Replay recorded NAVIG command sessions", no_args_is_help=True)
console = get_console()


@app.command("list")
def replay_list():
    """List recorded sessions available for replay."""
    from navig import console_helper as ch

    ch.warning("`replay` is not implemented — use: navig history list")
    raise typer.Exit(1)


@app.command("run")
def replay_run(
    session: str = typer.Argument(..., help="Session ID or name"),
    speed: float = typer.Option(1.0, "--speed", "-s", help="Playback speed multiplier"),
):
    """Replay a recorded session."""
    from navig import console_helper as ch

    # Never point at `history replay`: that RE-EXECUTES an operation's command, it does
    # not play a recording back. Nothing plays sessions back; `history show` only reads.
    ch.warning(
        "`replay run` is not implemented and nothing plays a session back — "
        "inspect a recorded operation with: navig history show <id>"
    )
    raise typer.Exit(1)
