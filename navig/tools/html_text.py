"""HTML bytes to readable text: character decoding and Markdown conversion.

One pass over the document, in time proportional to its size. Text is decoded once and never parsed
again, so ``&lt;int&gt;`` stays ``<int>`` instead of being taken for a tag by a later step.
"""

from __future__ import annotations

import codecs
import re
from html.parser import HTMLParser

# ── characters ───────────────────────────────────────────────────────────────

#: What browsers decode for a label (WHATWG Encoding): the superset, not the narrow standard.
_CHARSETS = {
    "ascii": "cp1252", "iso8859-1": "cp1252", "gb2312": "gb18030", "gbk": "gb18030",
    "shift_jis": "cp932", "euc_kr": "cp949",
}
_LABELS = {"x-sjis": "cp932", "windows-31j": "cp932", "x-gbk": "gb18030", "utf8mb4": "utf-8"}
_BOMS = (
    (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_META = re.compile(rb"<meta\s[^>]*?charset\s*=\s*[\"']?\s*([\w.:-]+)", re.I)


def _codec(label: str) -> str:
    """The Python codec for a charset label, or ``""`` for one nobody knows."""
    label = label.strip().strip("\"'").lower()
    if label in _LABELS:
        return _LABELS[label]
    try:
        name = codecs.lookup(label).name
        "".encode(name)  # rejects bytes-to-bytes codecs such as "hex"
    except (LookupError, ValueError, TypeError):
        return ""
    return _CHARSETS.get(name, name)


def decode_html(body: bytes, header_charset: str | None = None) -> str:
    """Decode a document as a browser would: BOM, then header, then ``<meta>``, then UTF-8."""
    for bom, name in _BOMS:
        if body.startswith(bom):
            return body[len(bom):].decode(name, "replace")
    name = _codec(header_charset) if header_charset else ""
    if not name and (meta := _META.search(body[:4096])):
        name = _codec(meta[1].decode("ascii", "replace"))
        if name.startswith("utf-16"):
            name = "utf-8"  # the tag was readable as ASCII, so the label is wrong
    if name:
        return body.decode(name, "replace")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A capped body may end inside a character, which only a page seen to be UTF-8 can do.
        if exc.reason == "unexpected end of data" and not body[: exc.start].isascii():
            return body[: exc.start].decode("utf-8")
        return body.decode("cp1252", "replace")


# ── markdown ─────────────────────────────────────────────────────────────────

_SKIP = frozenset({"script", "style", "noscript"})
#: Newlines a tag asks for around itself.
_BREAKS = {
    **dict.fromkeys(
        "address article aside blockquote body details dialog div dd dl dt fieldset figcaption figure "
        "footer form header hr li main nav ol option section summary tbody tfoot thead tr ul".split(), 1),
    **dict.fromkeys("p pre table title h1 h2 h3 h4 h5 h6".split(), 2),
}
#: Formatting inside a word or a sentence. Any other tag separates its text from what is around it.
_INLINE = frozenset(
    "a abbr b bdi bdo cite code del dfn em font i ins kbd mark q s samp small strong sub sup u var "
    "wbr".split()
)
_BACKTICKS = re.compile(r"`+")
_SPACES = re.compile(r"[ \t\n\r\f\v]+")


def _spaced(match: re.Match[str]) -> str:
    return "\n" if "\n" in match[0] else " "


class _Markdown(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str | None = None
        self._title: list[str] | None = None
        self._svg = 0
        self._skip = 0
        self._out: list[str] = []
        self._gap = 0  # newlines owed before the next text
        self._space = False  # a space owed before the next text
        self._marker = ""  # "- " or "## ", written with the first text that follows
        self._heading = False
        self._coded = 0
        # An open <a>, <code> or <pre> collects its own text. A link is always the innermost one:
        # <code> inside a link is written as plain link text.
        self._link: tuple[str, list[str]] | None = None
        self._code: list[str] | None = None
        self._pre: list[str] | None = None

    # writing ---------------------------------------------------------------

    def _break(self, lines: int) -> None:
        if self._link is not None or self._heading:
            self._separate()
        elif not self._marker:  # "- " waits for its text, whatever wraps it
            self._gap = max(self._gap, lines)

    def _separate(self) -> None:
        inner = self._link[1] if self._link else self._code
        if inner is not None:
            inner.append(" ")
        else:
            self._space = True

    def _write(self, text: str) -> None:
        """Append *text* to the page after whatever break, marker or space is owed."""
        body = text.lstrip(" \n")
        if len(body) < len(text):
            if "\n" in text[: len(text) - len(body)] and not self._heading:
                self._gap = max(self._gap, 1)
            else:
                self._space = True
        if not body:
            return
        if self._out and self._gap:
            self._out.append("\n" * self._gap)
        elif self._out and self._space:
            self._out.append(" ")
        if self._marker:
            self._out.append(self._marker)
        self._gap, self._space, self._marker = 0, False, ""
        kept = body.rstrip(" \n")
        self._out.append(kept.replace("\n", " ") if self._heading else kept)
        if len(kept) < len(body):
            if "\n" in body[len(kept):] and not self._heading:
                self._gap = 1
            else:
                self._space = True

    def _inline(self, text: str) -> None:
        """Send finished inline text to the innermost open collector, or to the page."""
        if self._link is not None:
            self._link[1].append(text)
        elif self._code is not None:
            self._code.append(text)
        elif self._pre is not None:
            self._pre.append(text)
        else:
            self._write(text)

    # collectors ------------------------------------------------------------

    def _end_code(self) -> None:
        if self._code is None:
            return
        self._end_link()
        text, self._code = "".join(self._code), None
        body = text.strip()
        if body:
            text = text.replace(body, f"`{body}`", 1)
        self._inline(text)

    def _end_link(self) -> None:
        if self._link is None:
            return
        (href, parts), self._link = self._link, None
        text = "".join(parts)
        body = _SPACES.sub(" ", text).strip()
        lead = " " if text[:1].isspace() else ""
        tail = " " if body and text[-1:].isspace() else ""
        self._inline(f"{lead}[{body}]({href}){tail}" if body else f" {href} ")

    def _end_pre(self) -> None:
        if self._pre is None:
            return
        self._end_link()
        text, self._pre = "".join(self._pre).replace("\r", ""), None
        lines = [line.rstrip() for line in text.split("\n")]
        body = "\n".join(lines).strip("\n")
        self._gap = 2
        if body:
            fence = "`" * max(3, 1 + max(map(len, _BACKTICKS.findall(body)), default=0))
            if self._out:
                self._out.append("\n\n")
            self._out.append(f"{fence}\n{body}\n{fence}")
            self._marker = ""

    # tags ------------------------------------------------------------------

    def handle_starttag(self, tag: str, raw: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "svg":
            self._svg += 1
        elif tag == "title" and self.title is None and not self._svg:
            self._title = []
        if self._pre is not None and tag != "pre":
            if tag == "a":
                self._open_link(raw)
            elif tag == "br" or (tag in _BREAKS and self._pre and not self._pre[-1].endswith("\n")):
                (self._link[1] if self._link else self._pre).append("\n")
            return
        if tag in _BREAKS and self._link is None:
            self._end_code()
        if tag == "pre":
            self._end_pre()
            self._end_link()
            self._end_code()
            self._heading = False
            self._break(2)
            self._pre = []
        elif tag == "a":
            self._open_link(raw)
        elif tag == "code":
            self._coded += 1
            if self._code is None and self._link is None:
                self._code = []
        elif tag == "br":
            if self._code is None and self._link is None and not self._heading and not self._gap:
                self._gap = 1
            else:
                self._separate()
        elif tag in _BREAKS:
            if _BREAKS[tag] == 2 or tag in ("li", "ul", "ol", "tr"):
                self._heading = False
            if tag == "li" and self._link is None:
                self._marker = ""
            self._break(_BREAKS[tag])
            if self._link is not None:
                return
            if tag == "li":
                self._marker = "- "
            elif tag[0] == "h" and tag[1:].isdigit():
                self._marker = ("- " if self._marker == "- " else "") + "#" * int(tag[1]) + " "
                self._heading = True
        elif tag not in _INLINE and not (tag == "span" and self._coded):
            self._separate()

    def _open_link(self, raw: list[tuple[str, str | None]]) -> None:
        self._end_link()
        href = (dict(raw).get("href") or "").strip()
        if href:
            self._link = (href, [])

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "svg":
            self._svg = max(0, self._svg - 1)
        elif tag == "title" and self._title is not None:
            self.title, self._title = _SPACES.sub(" ", "".join(self._title)).strip(), None
        if tag == "pre":
            self._end_pre()
        elif tag == "a":
            self._end_link()
        elif self._pre is not None:
            if tag in _BREAKS and self._pre and not self._pre[-1].endswith("\n"):
                self._pre.append("\n")
        elif tag == "code":
            self._coded = max(0, self._coded - 1)
            if self._link is None:
                self._end_code()
        elif tag in _BREAKS:
            if self._link is None:
                self._end_code()
            if tag[0] == "h" and tag[1:].isdigit():
                self._heading = False
            if tag in ("li", "ul", "ol") or tag[1:].isdigit():
                self._marker = ""  # nothing was written after it
            self._break(_BREAKS[tag])
        elif tag not in _INLINE and not (tag == "span" and self._coded):
            self._separate()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._title is not None:
            self._title.append(data)
        if self._pre is not None:
            (self._link[1] if self._link else self._pre).append(data)
            return
        text = _SPACES.sub(_spaced, data)
        self._inline(text.replace("\n", " ") if self._code is not None else text)

    def finish(self) -> str:
        self.close()
        self._end_pre()
        self._end_link()
        self._end_code()
        return "".join(self._out)


def html_to_markdown(html_content: str) -> dict[str, str | None]:
    """Convert HTML to Markdown-like text: ``text``, and ``title`` if the page has one."""
    page = _Markdown()
    page.feed(html_content)
    text = page.finish()
    return {"text": text, "title": page.title}
