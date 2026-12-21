"""`navig script run <name> --flag value` hands the flag to the script.

The command reference documents `navig script run process_data --input file.csv`; the
command answered "No such option: --input", because nothing told the parser that the
words after the name are the script's.
"""

from __future__ import annotations

import sys

from typer.testing import CliRunner

import navig.commands.script as script_mod

runner = CliRunner()


def _script(tmp_path, monkeypatch, body: str):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "process_data.py").write_text(body, encoding="utf-8")
    monkeypatch.setattr(script_mod, "_get_scripts_dir", lambda: scripts)
    return tmp_path / "seen.txt"


def test_options_after_the_name_reach_the_script(tmp_path, monkeypatch) -> None:
    seen = tmp_path / "seen.txt"
    _script(
        tmp_path,
        monkeypatch,
        f"import sys, pathlib\npathlib.Path({str(seen)!r}).write_text('|'.join(sys.argv[1:]))\n",
    )
    result = runner.invoke(
        script_mod.script_app, ["run", "process_data", "--input", "file.csv", "-v", "extra"]
    )
    assert result.exit_code == 0, result.output
    assert seen.read_text() == "--input|file.csv|-v|extra"


def test_a_failing_script_still_exits_nonzero(tmp_path, monkeypatch) -> None:
    _script(tmp_path, monkeypatch, "import sys\nsys.exit(3)\n")
    result = runner.invoke(script_mod.script_app, ["run", "process_data", "--input", "x"])
    assert result.exit_code == 1


def test_the_interpreter_is_this_one(tmp_path, monkeypatch) -> None:
    """The script must run on the interpreter NAVIG runs on, not whatever `python` is."""
    seen = tmp_path / "exe.txt"
    _script(
        tmp_path,
        monkeypatch,
        f"import sys, pathlib\npathlib.Path({str(seen)!r}).write_text(sys.executable)\n",
    )
    assert runner.invoke(script_mod.script_app, ["run", "process_data"]).exit_code == 0
    assert seen.read_text().lower() == sys.executable.lower()
