"""The house list table: its free-text column stays readable on a narrow terminal.

Rich shrinks wrappable columns first, down to nothing. A house list has short ``no_wrap``
columns and one wrappable one, which is the one that says what the row is, so on 80 columns
``navig todo list`` showed ids, dates and states and no task. The shared console passes every
table it prints through :func:`fit`.
"""

from __future__ import annotations

import copy
import sys
from dataclasses import replace
from functools import lru_cache
from typing import Any

MIN_TEXT_WIDTH = 16
_INDENT = 4


def fit(renderable: Any) -> Any:
    """*renderable*, or for a house list a copy that knows the narrow-terminal layout."""
    module = sys.modules.get("rich.table")  # nothing built a table if it was never imported
    if module is None or type(renderable) is not module.Table or renderable.box is not None:
        return renderable
    fitted = copy.copy(renderable)
    fitted.__class__ = _fitting_table()
    return fitted


@lru_cache(maxsize=1)
def _fitting_table() -> Any:
    """Rich's ``Table`` with the narrow-terminal layout. Tables that fit are untouched."""
    from rich.padding import Padding
    from rich.segment import Segment
    from rich.table import Table as rich_table
    from rich.text import Text

    def blank(cell: Any) -> bool:
        text = cell if isinstance(cell, str) else getattr(cell, "plain", "x")
        return (Text.from_markup(text).plain if isinstance(cell, str) else text).strip() in ("", "—", "-")

    class FittingTable(rich_table):
        def __rich_console__(self, console: Any, options: Any) -> Any:
            yield from self._fitted(console, options)

        def _fitted(self, console: Any, options: Any) -> Any:
            plain = super().__rich_console__
            text_columns = [c for c in self.columns if not c.no_wrap and c.width is None]
            if (self.box is not None or self.title or self.caption or not self.rows or not text_columns
                    or len(text_columns) == len(self.columns) or self._has_room(console, options)):
                return plain(console, options)
            tight = copy.copy(self)
            tight.padding = (0, 1)
            if tight._has_room(console, options):
                return rich_table.__rich_console__(tight, console, options)
            return self._stacked(console, options, text_columns) or rich_table.__rich_console__(
                tight, console, options)

        def _has_room(self, console: Any, options: Any) -> bool:
            """Whether every free-text column gets its whole text or a readable width."""
            fixed = needed = 0
            for column in self.columns:
                width = self._measure_column(console, options.update(width=10_000), column).maximum
                if column.no_wrap or column.width is not None:
                    fixed += width
                else:
                    needed += min(width, MIN_TEXT_WIDTH + self._get_padding_width(column._index))
            return fixed + needed <= options.max_width

        def _short_table(self, columns: list[Any]) -> Any:
            short = FittingTable(box=None, show_header=self.show_header, padding=(0, 1),
                                 header_style=self.header_style, row_styles=self.row_styles, style=self.style)
            short.columns = [replace(c, _index=i) for i, c in enumerate(columns)]
            short.rows = self.rows
            return short

        def _stacked(self, console: Any, options: Any, text_columns: list[Any]) -> list[Any] | None:
            """Each row's short columns on one line and its text on the next, or None.

            A column with nothing in it is left out: there is no room for it here.
            """
            kept = [c for c in self.columns if c not in text_columns and not all(map(blank, c._cells))]
            below: list[Any] = []
            short = self._short_table(kept)
            while len(kept) > 1 and not short._has_room(console, options):
                below.insert(0, kept.pop())  # whole values below the row, not every id cut short
                short = self._short_table(kept)
            under = [(c, list(c._cells), "") for c in text_columns]
            under += [(c, list(c._cells), console.render_str(c.header).plain if isinstance(c.header, str) else "")
                      for c in below]
            if not kept or not all(isinstance(cell, (str, Text)) for _, cells, _ in under for cell in cells):
                return None
            lines = console.render_lines(short, options, pad=False)
            head = 1 if self.show_header else 0
            if len(lines) != head + len(self.rows):
                return None  # a cell spans lines, so rows and lines no longer match up
            out: list[Any] = []
            for number, line in enumerate(lines):
                out += [*line, Segment.line()]
                if number < head:
                    continue
                texts = []
                for column, values, label in under:
                    value = values[number - head]
                    if blank(value):
                        continue
                    text = console.render_str(value) if isinstance(value, str) else value.copy()
                    text.stylize_before(console.get_style(column.style))
                    texts.append(Text(f"{label}: ", style="dim").append_text(text) if label else text)
                if texts:
                    out.append(Padding(Text("  ·  ").join(texts), (0, 0, 0, _INDENT)))
            return out

    return FittingTable
