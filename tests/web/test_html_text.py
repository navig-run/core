"""HTML to text: nothing the page says may be lost, changed or taken for markup."""

from __future__ import annotations

import time
import types

import pytest

from navig.tools import web
from navig.tools.html_text import decode_html, html_to_markdown


def md(html: str) -> str:
    return html_to_markdown(html)["text"] or ""


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>AT&amp;T said 5 &lt; 6 &amp;&amp; it&#39;s &#x20AC;5 caf&eacute;</p>",
         "AT&T said 5 < 6 && it's €5 café"),
        ("<p>Vec&lt;int&gt; and <code>&lt;div&gt;</code></p>", "Vec<int> and `<div>`"),
        ("<p>&amp;lt;b&amp;gt;</p>", "&lt;b&gt;"),  # a page about escaping
        ("<p>one <b>H</b>ello, <a href='/x?a=1&amp;b=2'>x</a>.", "one Hello, [x](/x?a=1&b=2)."),
        ("last word is AT&T", "last word is AT&T"),
        ("<h2>\n Big <a href=/t>title</a>\n more</h2><p>x", "## Big [title](/t) more\n\nx"),
        ("<ul><li>a<li><p>b</p></li><li></li><li>c</ul>end", "- a\n- b\n\n- c\nend"),
        ("<a href=/c><h3>Card</h3><p>desc</p></a>", "[Card desc](/c)"),
        ("<code>f(<a href=/T>T</a>)</code> <a href=/y><code>bar</code></a>", "`f([T](/T))` [bar](/y)"),
        ("<td>1</td><td>2</td>", "1 2"),
        ("a<script>if (1 < 2) x()</script><style>p{}</style><noscript>no</noscript>b", "ab"),
    ],
)
def test_text_survives_conversion(html, text):
    assert md(html) == text


def test_code_blocks_keep_their_indentation():
    html = ("<pre><code><span>def</span> f(a):\n    if a &lt; 1:\n        return  a\n</code></pre>after"
            "<pre>a<br>b</pre><pre>```</pre>")
    assert md(html) == (
        "```\ndef f(a):\n    if a < 1:\n        return  a\n```\n\nafter\n\n```\na\nb\n```\n\n"
        "````\n```\n````"
    )


def test_the_title_is_the_documents_not_an_icons():
    page = html_to_markdown("<svg><title>icon</title></svg><title>A &amp;\n B</title>x")
    assert page["title"] == "A & B"
    assert html_to_markdown("<p>x")["title"] is None


@pytest.mark.parametrize("tag", ["<p>", "<a href=/x>", "<li>", "<h2>", "<pre>", "<code>", "<div>"])
def test_unclosed_tags_do_not_slow_it_down(tag):
    started = time.monotonic()
    assert md(f"{tag}w " * 20_000).count("w") == 20_000
    assert time.monotonic() - started < 5  # the previous converter needed over 30 s for most


@pytest.mark.parametrize(
    ("body", "header", "text"),
    [
        ("é€".encode(), None, "é€"),
        ("é".encode("latin-1"), None, "é"),
        (b"\x93hi\x94", "ISO-8859-1", "“hi”"),
        ("镕".encode("gbk"), "gb2312", "镕"),
        ('<meta charset="Shift_JIS">①'.encode("cp932"), None, '<meta charset="Shift_JIS">①'),
        ('<script charset="latin-1"></script>é'.encode(), None, '<script charset="latin-1"></script>é'),
        ("\ufeffé".encode("utf-16-le"), "utf-8", "é"),
        ("caf\xe9".encode("latin-1"), None, "café"),
        ("éa€".encode()[:-1], None, "éa"),  # the size cap cut a character in half
        (b"x", "no-such-charset", "x"),
        (b"x", "hex", "x"),
    ],
)
def test_bytes_are_decoded_as_a_browser_would(body, header, text):
    assert decode_html(body, header) == text


def _fetch(monkeypatch, body: bytes, content_type: str):
    monkeypatch.setattr(web, "TRAFILATURA_AVAILABLE", False)
    monkeypatch.setattr("navig.net.ssrf.check_url", lambda *_a, **_k: None)
    response = types.SimpleNamespace(
        url="https://example.com/", status_code=200, reason="OK", content=body,
        headers={"content-type": content_type},
    )
    monkeypatch.setattr("navig.net.ssrf.safe_get", lambda *_a, **_k: response)
    result = web.web_fetch("https://example.com/", use_cache=False)
    assert result.success, result.error
    return result


def test_web_fetch_reads_utf8_when_the_header_names_no_charset(monkeypatch):
    assert _fetch(monkeypatch, "<title>é</title><p>café &amp; thé".encode(), "text/html").text == (
        "é\n\ncafé & thé"
    )


def test_web_fetch_leaves_plain_text_alone(monkeypatch):
    body = "def f():\n    return a<b  and c&amp;d\n"
    assert _fetch(monkeypatch, body.encode(), "text/plain; charset=utf-8").text == body.strip()


def test_a_long_run_of_backticks_is_fenced_in_one_pass():
    run = "`" * 200_000
    started = time.perf_counter()
    text = md(f"<pre>{run}</pre>")
    assert time.perf_counter() - started < 5  # took over 30 s when the fence grew one by one
    assert text == f"{run}`\n{run}\n{run}`"
