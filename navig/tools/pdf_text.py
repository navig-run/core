"""Text of a PDF somebody else wrote.

Parsing runs in a child process: a hostile or broken file can loop or eat memory, and a thread
cannot be stopped. The child prints one JSON line per page, so a read that runs out of time still
keeps the pages it finished.
"""

from __future__ import annotations

import sys

if __name__ == "__main__":
    # Run by path, Python puts this folder first, and its modules would shadow installed ones.
    sys.path.pop(0)

import json
import logging
import subprocess
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024
_MAX_PAGES = 2000
_MAX_CHARS = 2_000_000
_MAX_MEMORY = 1024 * 1024 * 1024
#: Several pages with less text each than this carry a stamp or a page number, not their content.
_MIN_PAGE_CHARS = 40
#: Fonts draw these as one glyph, so a search for "finding" would miss the word.
_LIGATURES = str.maketrans({
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
    "\ufb05": "st", "\ufb06": "st", "\x00": "",
})


@dataclass(frozen=True)
class PdfText:
    #: ``complete``, ``partial`` or ``failed``, with the reason the page reader reports.
    status: str
    reason: str
    text: str = ""
    title: str = ""
    pages: int = 0


def read_pdf(data: bytes, timeout: float) -> PdfText:
    """Extract the text layer within ``timeout`` seconds. Blocking; never raises."""
    from navig.platform.process import CREATE_NO_WINDOW  # noqa: PLC0415

    timed_out = False
    try:
        out = subprocess.run(  # noqa: S603 - our own interpreter and file, no user argument
            [sys.executable, __file__], input=data, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout, creationflags=CREATE_NO_WINDOW,
        ).stdout
    except subprocess.TimeoutExpired as exc:
        out, timed_out = exc.stdout or b"", True
    except OSError as exc:
        logger.warning("could not start the PDF reader: %s", type(exc).__name__)
        return PdfText("failed", "pdf_unreadable")
    return _collect(out, timed_out)


def _collect(out: bytes, timed_out: bool) -> PdfText:
    head: dict[str, Any] = {}
    texts: list[str] = []
    ended = ""
    for line in out.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            break  # killed while writing this line
        if isinstance(item, str):
            texts.append(item)
        elif "end" in item:
            ended = item["end"]
        else:
            head = item
    if ended and ended != "ok":
        return PdfText("failed", ended)

    text = "\n\n".join(t for t in texts if t)
    title, pages = head.get("title", ""), head.get("pages", 0)
    whole = ended == "ok" and len(texts) == pages
    if not text:
        reason = "timeout" if timed_out else "scanned_pdf" if whole and pages else "pdf_unreadable"
        return PdfText("failed", reason, title=title, pages=pages)
    if not whole:
        return PdfText("partial", "pdf_cut", text, title, pages)
    if pages > 1 and sum(1 for t in texts if len(t) < _MIN_PAGE_CHARS) * 2 > pages:
        return PdfText("partial", "scanned_pages", text, title, pages)
    return PdfText("complete", "pdf", text, title, pages)


# ── the child ────────────────────────────────────────────────────────────────


def _clean(value: object) -> str:
    text = str(value or "").translate(_LIGATURES)
    return text.encode("utf-8", "replace").decode("utf-8").strip()  # broken fonts: lone surrogates


def _limit_memory() -> None:
    """Linux only: elsewhere the size cap and the deadline are the bounds."""
    if sys.platform == "linux":
        import resource  # noqa: PLC0415

        resource.setrlimit(resource.RLIMIT_AS, (_MAX_MEMORY, _MAX_MEMORY))


def _child() -> None:
    def say(item: object) -> None:
        sys.stdout.write(json.dumps(item) + "\n")
        sys.stdout.flush()

    try:
        import pypdf  # noqa: PLC0415
    except ImportError:
        return say({"end": "pdf_support_missing"})
    import io  # noqa: PLC0415

    try:
        _limit_memory()
        reader = pypdf.PdfReader(io.BytesIO(sys.stdin.buffer.read()))
        if reader.is_encrypted and not reader.decrypt(""):
            return say({"end": "pdf_password"})
        pages = len(reader.pages)
        try:
            title = _clean(reader.metadata.title if reader.metadata else "")
        except Exception:  # noqa: BLE001 - a broken title must not lose the text
            title = ""
    except Exception:  # noqa: BLE001 - whatever is wrong with the file, it cannot be read
        return say({"end": "pdf_unreadable"})
    say({"pages": pages, "title": title[:300]})
    size = 0
    for number in range(min(pages, _MAX_PAGES)):
        try:
            text = _clean(reader.pages[number].extract_text())
        except Exception:  # noqa: BLE001 - one broken page; it counts as a page without text
            text = ""
        say(text)
        size += len(text)
        if size > _MAX_CHARS:
            break
    say({"end": "ok"})


if __name__ == "__main__":
    _child()
