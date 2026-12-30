"""Full-text search across every registered space — no need to open the right one first.

A local index holds the text; every search first brings it up to date (file size and mtime decide
what to read again), newest edits first, within a time budget. A search that could not finish the
update says so. The index is a cache: a damaged one is deleted and rebuilt.

Only the operator's own spaces are searched by default. Registered code projects are included with
``projects=True`` — their READMEs would otherwise bury the answers.

Private areas (``linked_context.PRIVATE_SEGMENTS``: health, journal, …) are always searchable by the
operator in the terminal. For an agent, whose results are sent to the model provider, they are
withheld until ``ai.sources.private_spaces`` is on — and the withheld count is reported, so
"nothing found" is never confused with "not allowed to look".
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
import unicodedata
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from navig.spaces.linked_context import is_denied, is_private

logger = logging.getLogger(__name__)

TEXT_SUFFIXES = frozenset({".md", ".txt", ".csv"})
MAX_FILE_BYTES = 512 * 1024
SNIPPET_CHARS = 280

#: Not the operator's knowledge: dependencies, generated output, archives, other people's code.
SKIP_DIRS = frozenset(
    {
        "node_modules", "__pycache__", "venv", "site-packages", "dist", "build", "vendor", "repos",
        "backups", "archive", "temp", "tmp", "logs", "screenshots", "crawls", "generated",
        "extensions", "extentions",
    }
)
#: The dot-folders worth reading; every other one is machinery.
NAVIG_KEEP = frozenset({"plans", "wiki", "refs", "memory"})

_WORD = re.compile(r"[^\W_]+", re.UNICODE)

#: Accented Latin letter -> plain letter, one for one so offsets stay valid. Cyrillic is left
#: alone (``й`` is not an accented ``и``), matching what the FTS index folds.
_PLAIN = {
    code: parts[0]
    for code in (*range(0xC0, 0x250), *range(0x1E00, 0x1F00))
    if (parts := unicodedata.normalize("NFD", chr(code)))[0].isascii() and len(parts) > 1
}


def _fold(text: str) -> str:
    """Case and Latin accents removed, so ``retraction`` finds ``rétraction``."""
    low = text.casefold()
    return low if low.isascii() else low.translate(_PLAIN)


@dataclass(frozen=True)
class Hit:
    space: str
    rel: str
    path: Path
    title: str
    snippet: str
    line: int
    score: float
    mtime: float


@dataclass
class SearchResult:
    hits: list[Hit] = field(default_factory=list)
    files_read: int = 0
    withheld: int = 0
    #: False when the time budget ended before every space was read, or a space was missing.
    complete: bool = True
    #: Spaces whose folder is not there now (a drive not mounted); their old text is not served.
    unavailable: list[str] = field(default_factory=list)


def _stems(query: str) -> list[str]:
    """Query words cut to a stem: ``анализы``/``анализов`` and ``invoice``/``invoices`` meet."""
    out: list[str] = []
    for word in _WORD.findall(_fold(query)):
        stem = word[:-2] if len(word) >= 6 else word[:-1] if len(word) == 5 else word
        if len(stem) >= 2 and stem not in out:
            out.append(stem)
    return out


def _is_link(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)  # Python 3.12+; junctions are Windows-only
    return os.path.islink(path) or bool(isjunction and isjunction(path))


def _files(root: Path, stop: float) -> Iterator[tuple[str, str, int, int]]:
    """``(path, rel, mtime_ns, size)``. Raises ``TimeoutError`` or ``OSError`` rather than
    ending early: the caller drops what a finished walk did not see."""
    pending = [(str(root), "")]
    while pending:
        if time.monotonic() > stop:
            raise TimeoutError
        here, prefix = pending.pop()
        in_navig = os.path.basename(here) == ".navig"
        try:
            entries = os.scandir(here)
        except FileNotFoundError:
            if not prefix:
                raise
            continue  # removed meanwhile, or a name Windows can list but not open
        with entries:
            for entry in entries:
                name = entry.name
                if entry.is_dir(follow_symlinks=False):
                    wanted = name in NAVIG_KEEP if in_navig else name == ".navig" or not name.startswith(".")
                    if wanted and name.lower() not in SKIP_DIRS and not _is_link(entry.path):
                        pending.append((entry.path, f"{prefix}{name}/"))
                elif os.path.splitext(name)[1].lower() in TEXT_SUFFIXES and entry.is_file(follow_symlinks=False):
                    stat = entry.stat(follow_symlinks=False)
                    if stat.st_size <= MAX_FILE_BYTES and not is_denied(prefix + name):
                        yield entry.path, prefix + name, stat.st_mtime_ns, stat.st_size


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, space TEXT NOT NULL, rel TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, text TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(rel, text, content='');
"""


def _refresh(conn: sqlite3.Connection, spaces: dict[str, Path], stop: float) -> bool:
    """Bring the index in line with the disk. True when it finished before *stop*."""
    complete = True
    changed: list[tuple[int, str, str, str, int]] = []
    for sid, root in spaces.items():
        rows = conn.execute("SELECT path, mtime_ns, size FROM docs WHERE space = ?", (sid,))
        known = {r[0]: (r[1], r[2]) for r in rows}
        try:
            # Half of what is left, so one huge space cannot starve the ones after it.
            now = time.monotonic()
            for path, rel, mtime, size in _files(root, now + (stop - now) / 2):
                if known.pop(path, None) != (mtime, size):
                    changed.append((mtime, path, sid, rel, size))
        except (TimeoutError, OSError) as exc:
            logger.debug("space search: %s not fully walked: %s", sid, type(exc).__name__)
            complete = False
            continue
        for path in known:  # a finished walk did not see it: gone
            _drop(conn, path)
    changed.sort(reverse=True)
    with ThreadPoolExecutor(max_workers=8) as pool:
        for at in range(0, len(changed), 64):
            if time.monotonic() > stop:
                complete = False
                break
            batch = changed[at : at + 64]
            for (mtime, path, sid, rel, size), text in zip(batch, pool.map(_read, [c[1] for c in batch]), strict=True):
                _drop(conn, path)
                if text is None:
                    complete = False
                    continue
                row = conn.execute(
                    "INSERT INTO docs (path, space, rel, mtime_ns, size, text) VALUES (?, ?, ?, ?, ?, ?)",
                    (path, sid, rel, mtime, size, text),
                )
                conn.execute("INSERT INTO words (rowid, rel, text) VALUES (?, ?, ?)", (row.lastrowid, rel, text))
            conn.commit()
    conn.commit()
    return complete


def _drop(conn: sqlite3.Connection, path: str) -> None:
    row = conn.execute("SELECT id, rel, text FROM docs WHERE path = ?", (path,)).fetchone()
    if row is not None:
        conn.execute("INSERT INTO words (words, rowid, rel, text) VALUES ('delete', ?, ?, ?)", tuple(row))
        conn.execute("DELETE FROM docs WHERE id = ?", (row[0],))


def _score(text: str, rel: str, patterns: list[re.Pattern[str]]) -> tuple[float, int]:
    """``(score, offset of the best line)``; 0 when too few of the words are present."""
    name = _fold(rel)
    low = _fold(text)
    present = 0
    score = 0.0
    for pattern in patterns:
        in_name = bool(pattern.search(name))
        count = sum(1 for _ in zip(range(20), pattern.finditer(low), strict=False))
        if in_name or count:
            present += 1
            score += (4.0 if in_name else 0.0) + count / (count + 3.0) * 2.0
    needed = len(patterns) if len(patterns) <= 2 else (len(patterns) * 2 + 2) // 3
    if present < needed:
        return 0.0, 0
    best, best_words, offset = 0, 0, 0
    for line in text.splitlines(keepends=True):
        folded = _fold(line)
        words = sum(1 for p in patterns if p.search(folded))
        if words > best_words:
            best, best_words = offset, words
        offset += len(line)
    # Words that meet on one line are about the same thing.
    return score * (present / len(patterns)) + 3.0 * best_words / len(patterns), best


def _title(text: str, path: Path) -> str:
    for line in text.splitlines()[:20]:
        if line.startswith("# "):
            return line[2:].strip()[:120]
    return path.stem


def own_spaces(*, projects: bool = False, disabled: bool = False) -> dict[str, Path]:
    """The spaces a search covers: the operator's own, plus registered projects on request.

    A space the operator turned off is left out unless *disabled* asks for it."""
    from navig.spaces.registry import load_registry  # noqa: PLC0415

    out: dict[str, Path] = {}
    for row in load_registry().get("spaces", []):
        sid, path = row.get("id"), row.get("path")
        if not (disabled or row.get("enabled", True)):
            continue
        if isinstance(sid, str) and isinstance(path, str) and (projects or row.get("source") != "external"):
            out.setdefault(sid, Path(path))
    return out


def search_spaces(
    query: str,
    *,
    limit: int = 10,
    include_private: bool = True,
    budget_s: float = 90.0,
    spaces: dict[str, Path] | None = None,
    index: Path | None = None,
) -> SearchResult:
    """Best matches for *query* over *spaces* (default: :func:`own_spaces`)."""
    from navig.storage.engine import Engine  # noqa: PLC0415

    spaces = own_spaces() if spaces is None else spaces
    stems = _stems(query)
    result = SearchResult()
    result.unavailable = [sid for sid, root in spaces.items() if not root.is_dir()]
    result.complete = not result.unavailable
    spaces = {sid: root for sid, root in spaces.items() if sid not in result.unavailable}
    if not stems or not spaces:
        return result
    if index is None:
        from navig.platform import paths  # noqa: PLC0415

        index = paths.data_dir() / "space-search.db"
    stop = time.monotonic() + budget_s
    if index.is_file() and not _looks_like_sqlite(index):
        _discard(index)
    for attempt in (1, 2):
        engine = Engine()
        damaged = False
        try:
            conn = engine.connect(index)
            conn.executescript(_SCHEMA)
            os.chmod(index, 0o600)  # it holds the text of private documents
            result.complete = _refresh(conn, spaces, stop) and not result.unavailable
            return _ranked(conn, stems, spaces, result, limit, include_private)
        except sqlite3.OperationalError:
            raise  # locked or full disk: the index itself is fine
        except sqlite3.DatabaseError:
            if attempt == 2:
                raise
            damaged = True
        finally:
            engine.close_all()
        if damaged:
            _discard(index)
    return result


def _looks_like_sqlite(path: Path) -> bool:
    with path.open("rb") as fh:
        head = fh.read(16)
    return not head or head == b"SQLite format 3\x00"


def _discard(index: Path) -> None:
    logger.warning("space search index is damaged; rebuilding it")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{index}{suffix}").unlink(missing_ok=True)


def _ranked(
    conn: sqlite3.Connection, stems: list[str], spaces: dict[str, Path], result: SearchResult, limit: int, private: bool
) -> SearchResult:
    marks = ",".join("?" * len(spaces))
    ids = list(spaces)
    result.files_read = conn.execute(f"SELECT count(*) FROM docs WHERE space IN ({marks})", ids).fetchone()[0]  # noqa: S608
    patterns = [re.compile(rf"(?<![^\W_]){re.escape(s)}", re.UNICODE) for s in stems]
    rows = conn.execute(
        "SELECT d.space, d.rel, d.path, d.mtime_ns, d.text FROM words JOIN docs d ON d.id = words.rowid "  # noqa: S608
        f"WHERE words MATCH ? AND d.space IN ({marks}) ORDER BY bm25(words, 4.0, 1.0) LIMIT 400",
        (" OR ".join(f'"{s}"*' for s in stems), *ids),
    )
    hits: list[Hit] = []
    for sid, rel, path, mtime, text in rows:
        score, at = _score(text, rel, patterns)
        if score <= 0:
            continue
        if not private and is_private(rel):
            result.withheld += 1
            continue
        snippet = " ".join(text[at : at + SNIPPET_CHARS].split())
        hits.append(
            Hit(sid, rel, Path(path), _title(text, Path(path)), snippet, text.count("\n", 0, at) + 1, score, mtime / 1e9)
        )
    hits.sort(key=lambda h: (-h.score, -h.mtime))
    result.hits = hits[:limit]
    return result
