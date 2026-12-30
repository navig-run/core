"""A list on a narrow terminal still says what each row is (``navig.console_table``)."""

from __future__ import annotations

from io import StringIO

import pytest
from rich.console import Console
from rich.table import Table

from navig import console_helper

console_helper._ensure_rich()
House = console_helper._SafeConsole

LONG = "Renew the passport before the trip in March"
SHORT_COLUMNS = ("ID", "State", "Category", "Due", "Left", "Repeat")


def _render(console, width: int, *, text=LONG, repeat="every week") -> str:
    table = Table(box=None, show_header=True, padding=(0, 2))
    for name in SHORT_COLUMNS[:2]:
        table.add_column(name, no_wrap=True)
    table.add_column("Task")
    for name in SHORT_COLUMNS[2:]:
        table.add_column(name, no_wrap=True)
    for ident in ("aaf245a6", "f667f9b1"):
        table.add_row(ident, "[red]● overdue[/red]", text, "health", "Fri 11 Dec · 10:00", "2 weeks ago", repeat)
    out = StringIO()
    console(file=out, width=width).print(table)
    return out.getvalue()


def test_rich_alone_loses_the_text():
    """The defect, so this file notices if Rich ever stops needing the fix."""
    assert "passport" not in _render(Console, 80)


@pytest.mark.parametrize("width", [80, 90, 100, 120])
def test_the_text_and_the_ids_survive_a_narrow_terminal(width):
    out = _render(House, width)
    flat = " ".join(out.split())
    assert flat.count("aaf245a6") == flat.count("f667f9b1") == 1
    assert "…" not in out
    for word in LONG.split():
        assert out.count(word) >= 2, word
    assert max(map(len, out.splitlines())) <= width


def test_a_table_that_fits_is_exactly_what_rich_draws():
    assert _render(House, 200) == _render(Console, 200)
    assert _render(House, 160) == _render(Console, 160)


def test_a_short_text_does_not_change_the_layout():
    assert _render(House, 110, text="ok") == _render(Console, 110, text="ok")


def test_text_sits_under_its_own_row():
    lines = [line.strip() for line in _render(House, 80).splitlines() if line.strip()]
    assert lines[0].split()[0] == "ID"
    assert lines[1].startswith("aaf245a6") and lines[2] == LONG
    assert lines[3].startswith("f667f9b1") and lines[4] == LONG


def test_an_empty_text_adds_no_line():
    assert len([line for line in _render(House, 80, text="").splitlines() if line.strip()]) == 3


def test_a_column_with_nothing_in_it_makes_way():
    out = _render(House, 80, repeat="[dim]—[/dim]")
    assert "Repeat" not in out and "Category" in out
    assert "Repeat" in _render(House, 200, repeat="—")


@pytest.mark.parametrize("width", [40, 50, 60])
def test_short_columns_that_do_not_fit_move_below_uncut(width):
    flat = " ".join(_render(House, width).split())
    assert "…" not in flat
    assert flat.count("aaf245a6") == 1 and "Repeat: every week" in flat


def test_the_table_itself_is_not_changed_by_printing_it():
    table = Table(box=None)
    table.add_column("ID", no_wrap=True)
    table.add_column("Text")
    table.add_row("x" * 30, LONG)
    before = (type(table), table.padding, len(table.columns))
    House(file=StringIO(), width=40).print(table)
    assert (type(table), table.padding, len(table.columns)) == before


def test_cells_that_are_not_text_and_boxed_tables_keep_richs_layout():
    from rich.panel import Panel

    assert _render(House, 80, text=Panel("x"))
    outs = []
    for console in (House, Console):
        table = Table()
        table.add_column("A", no_wrap=True)
        table.add_column("B")
        table.add_row("x" * 30, "words " * 20)
        out = StringIO()
        console(file=out, width=40).print(table)
        outs.append(out.getvalue())
    assert outs[0] == outs[1]
