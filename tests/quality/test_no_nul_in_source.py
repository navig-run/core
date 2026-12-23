"""Guard: a tracked text source file must never contain a NUL byte.

The bug this exists for
-----------------------
`scripts/test/tauri-bundle-guard.test.mjs` was written with a real `0x00` byte where
the two-character JS escape `\\0` was meant. JavaScript parses both to the same string,
so every test passed -- and **git classifies any file containing a NUL as binary**. Its
diff read `Bin 5145 -> 8811 bytes` and showed nothing.

That is how it survived review: the diff of the commit that introduced it was
unreadable, in the file whose entire job is to be reviewable. Nothing else in this repo
can see it -- ruff, tsc, eslint and every test are happy, because the *program* is
correct. Only the tooling around the file breaks.

The second shape, which is worse
--------------------------------
The same check catches a file saved in **UTF-16**, because UTF-16-encoded ASCII carries
a NUL after every character. Measured when this guard was written:
`core/navig/builtin/tools/app.tool.json` was UTF-16LE-with-BOM *and* had one stray
trailing byte, so it decoded as neither UTF-8 nor UTF-16 -- it could not be parsed as
JSON in any encoding at all. Its 57 sibling `*.tool.json` files all parse as UTF-8, so
this was an accident rather than a convention, and it shipped in the wheel that way.

A file that no encoding can read is invisible to a linter (never parsed), to a type
checker (not code) and to a test (nothing imports it). The NUL bytes are the only signal
it emits.

Scope
-----
Text-source extensions only, over the same tree the sibling byte-hygiene guard walks. A
NUL in a genuine binary is data; a NUL in a `.ts` file is a mistake or an encoding
accident. Deliberate NUL *values* stay expressible -- write the escape (`"\\0other"`,
`` `${a}\\0${b}` ``), which produces the identical string at runtime and leaves the
source readable. Both live cases in this tree were exactly that and were converted.

There is no exemption list. An entry here would assert that a file git cannot diff is
acceptable, which is the thing being prevented.
"""

from __future__ import annotations

import ast
import subprocess
import threading
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

# Built with explicit code points, never an escape sequence: a source file that
# writes "\0" one layer too shallow gets a real NUL and trips this very guard.
# That happened three times while this was being written.
_NUL = bytes([0])
_NUL_TEXT = chr(0)

# Extensions whose contents are source a human reads and git diffs. Deliberately a
# whitelist: the point is not "no NULs anywhere" (a .png is full of them) but "no
# NULs in something that is supposed to be text".
_TEXT_SUFFIXES = {
    ".py", ".pyi", ".rs", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".md", ".txt", ".rst", ".css", ".scss", ".html", ".svg", ".xml",
    ".sh", ".bash", ".ps1", ".bat", ".cmd", ".sql", ".env", ".lock",
    # Other tracked, executable source formats: a NUL or UTF-16 save breaks them the same way.
    ".pyw", ".ahk", ".psm1", ".psd1", ".tf", ".go", ".dart", ".bats",
    ".jsonl", ".xsd", ".tape", ".service", ".conf", ".hbs",
}

# Measured at 12,519 text files. The floor sits far below that so ordinary churn cannot
# trip it, and far above the zero a mis-rooted walk would produce.
_MIN_TEXT_FILES = 5_000


@lru_cache(maxsize=1)
def _scan() -> tuple[tuple[tuple[str, int], ...], int]:
    """((offender, nul-count), ...), text files seen.

    Scoped to TRACKED files. An `os.walk` here reads whatever happens to be on the
    machine -- a gitignored `.backup/` holding vendored site-packages, a stray
    `desktop.ini`, a developer's `pytest_output.txt` -- and fails for reasons that have
    nothing to do with the commit. Measured: the walk reported 5 offenders, all
    untracked; `git ls-files` reported 3, all real. What ships is what is tracked.

    One pass, cached: this runs on every change via `sourceGuardArgs`.
    """
    return _scan_index(REPO)


def _scan_index(root: Path) -> tuple[tuple[tuple[str, int], ...], int]:
    """Scan the INDEX blobs of every tracked text file, not the working-tree copies.

    The bytes that get committed and pushed are the staged ones. Reading the working
    tree let a staged NUL through whenever the local copy had been cleaned without
    restaging: the guard read the corrected file while the commit carried the bad blob.
    """
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-s", "-z"],
            cwd=root,
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        # Returning an empty scan would look exactly like a clean run; the floor below
        # turns that into a loud failure instead.
        return (), 0

    blobs: list[tuple[str, str]] = []  # (object id, path)
    for entry in listing.decode("utf-8", "replace").split(_NUL_TEXT):
        if not entry:
            continue
        meta, _, rel = entry.partition("\t")
        mode, oid, _stage = meta.split(" ")
        if not mode.startswith("100"):
            continue  # a symlink or submodule: no file bytes of its own
        if Path(rel).suffix.lower() not in _TEXT_SUFFIXES:
            continue
        blobs.append((oid, rel))
    if not blobs:
        return (), 0

    try:
        proc = subprocess.Popen(
            ["git", "cat-file", "--batch"],
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return (), 0
    # Feed the ids from a thread: cat-file streams output while it reads, so writing every
    # id before reading would deadlock once both pipe buffers fill.
    request = "".join(f"{oid}\n" for oid, _ in blobs).encode("ascii")

    def _feed() -> None:
        try:
            proc.stdin.write(request)  # type: ignore[union-attr]
        finally:
            proc.stdin.close()  # type: ignore[union-attr]

    writer = threading.Thread(target=_feed, daemon=True)
    writer.start()
    offenders: list[tuple[str, int]] = []
    seen = 0
    out = proc.stdout
    assert out is not None
    try:
        for _oid, rel in blobs:
            header = out.readline().split()
            if len(header) != 3:
                continue  # "<oid> missing": nothing to read
            data = out.read(int(header[2]))
            out.read(1)  # the trailing newline after each object
            seen += 1
            count = data.count(_NUL)
            if count:
                offenders.append((rel, count))
    finally:
        writer.join(timeout=60)
        proc.wait(timeout=60)
    return tuple(sorted(offenders)), seen


def test_the_scan_actually_reads_the_tree() -> None:
    """Stated as a presence: a scan that found nothing reports no offenders."""
    _, seen = _scan()
    assert seen >= _MIN_TEXT_FILES, (
        f"only {seen} text files found (expected >= {_MIN_TEXT_FILES}) -- the walk is "
        f"mis-rooted at {REPO}, so this guard read almost nothing."
    )
    assert (REPO / "core" / "navig").is_dir() and (REPO / "plugins").is_dir(), (
        f"{REPO} does not look like the repo root; every count below it is meaningless"
    )


def test_the_scan_reads_the_staged_bytes_not_the_working_copy(tmp_path: Path) -> None:
    """A staged NUL whose working copy was cleaned without restaging is still pushed."""
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, timeout=60)

    git("init", "-q")
    bad = tmp_path / "bad.py"
    bad.write_bytes(b"x = 'a" + _NUL + b"b'\n")
    (tmp_path / "ok.py").write_bytes(b"y = 1\n")
    git("add", "bad.py", "ok.py")
    bad.write_bytes(b"x = 'ab'\n")  # cleaned locally, never restaged

    offenders, seen = _scan_index(tmp_path)
    assert seen == 2
    assert offenders == (("bad.py", 1),), f"the staged NUL was missed: {offenders}"


def test_no_nul_bytes_in_text_source() -> None:
    offenders, _ = _scan()
    assert not offenders, (
        "these text source files contain NUL bytes:\n"
        + "\n".join(f"    {path}  ({n} NUL byte{'s' if n > 1 else ''})" for path, n in offenders)
        + "\n\ngit classifies a file containing a NUL as BINARY, so its diff renders as "
        "`Bin <n> -> <m> bytes` and shows nothing -- the change cannot be reviewed, and "
        "nothing else in this repo can see the problem because the program itself is "
        "valid.\n\n"
        "If the NUL is deliberate, write the escape instead (`\"\\0\"` in Python, "
        "`` `${a}\\0${b}` `` in JS, `\"\\u0000\"` in JSON): identical value at runtime, readable "
        "source.\n"
        "If the file is UTF-16, it is an encoding accident -- re-save it as UTF-8. Such a "
        "file may not parse in ANY encoding, and no linter or test will tell you."
    )


def test_this_guards_own_strings_render_no_nul() -> None:
    """A `\\0` or `\\u0000` in a non-raw string here is a REAL NUL at runtime: it hides in
    the docstring and in the failure message that is meant to show the escape to type."""
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    hits = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _NUL_TEXT in node.value
    ]
    assert not hits, f"string literals that evaluate to a NUL, at lines {hits}"
