"""The fixture corpus. Each page states what a correct reader must report.

``expect`` is the only acceptable claim:

* ``complete`` -- the facts are on the page and must all be reported.
* ``abstain``  -- no reader may call this page complete (dead shell, login, 429 ...).

Facts a page renders with JavaScript exist in the served HTML only inside ``<script>``,
which every extractor drops, so finding one proves that the page was executed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

LOREM = (
    "This paragraph is ordinary prose that a reader would expect to find in the body of a "
    "published page, with enough words in it to look like an article and not like a menu. "
)
NAV = "".join(
    f'<li><a href="/nav/{i}">{name}</a></li>'
    for i, name in enumerate(
        ["Home", "Products", "Pricing", "Solutions", "Developers", "Documentation", "Community",
         "Partners", "Careers", "About us", "Contact", "Press", "Status", "Security", "Privacy",
         "Terms", "Cookies", "Sign in", "Start free trial", "Enterprise", "Startups", "Events",
         "Webinars", "Podcast", "Newsletter", "Support centre", "Accessibility", "Sitemap"] * 2
    )
)
CONSENT = (
    '<div class="cookie-consent" role="dialog"><h2>We value your privacy</h2><p>'
    + "We and our 842 partners store and access cookies on your device to personalise ads. "
    "You can accept all cookies, reject all, or manage your cookie preferences at any time. " * 4
    + "</p><button>Accept all</button><button>Reject all</button></div>"
)


def doc(body: str, *, title: str = "Fixture", head: str = "") -> str:
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>'
        f"{head}</head><body>{body}</body></html>"
    )


@dataclass(frozen=True)
class Page:
    path: str
    kind: str  # static | js | layout | terminal
    body: str = ""
    facts: tuple[str, ...] = ()
    expect: str = "complete"
    final: str = ""  # expected effective path, when it differs from ``path``
    links: tuple[str, ...] = ()  # paths a research read must offer
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    ctype: str = "text/html; charset=utf-8"
    delay: float = 0.0  # seconds before the server answers


def _shell(script: str, *, title: str = "Fixture", before: str = "", attrs: str = "") -> str:
    return doc(f'{before}<div id="root"></div><script{attrs}>{script}</script>', title=title)


_RENDER = "document.getElementById('root').innerHTML="

_STATIC = [
    Page("/s/article", "static", doc(
        "<main><article><h1>Orbit database 7.3 storage engine</h1>"
        f"<p>{LOREM}</p><p>Orbit 7.3 stores pages of 16 KiB and compresses them with zstd.</p>"
        f"<p>{LOREM}</p><p>The default checkpoint interval is 45 seconds.</p></article></main>",
        title="Orbit storage"), ("16 KiB", "45 seconds")),
    Page("/s/short", "static", doc("<p>Latest stable version: 4.2.1</p>", title="version"),
         ("4.2.1",)),
    Page("/s/noscript", "static", doc(
        "<noscript>Please enable JavaScript to use comments.</noscript><article>"
        f"<h1>Kestrel limits</h1><p>{LOREM}</p><p>Kestrel accepts 512 connections per worker.</p>"
        f"<p>{LOREM}</p></article>", title="Kestrel"), ("512 connections",)),
    Page("/s/next-ssr", "static", doc(
        f'<div id="__next"><main><h1>Heron 2 pricing</h1><p>{LOREM}</p>'
        "<p>Heron 2 costs 19 dollars per seat.</p></main></div>"
        '<script id="__NEXT_DATA__" type="application/json">{"props":{}}</script>',
        title="Heron"), ("19 dollars",)),
    Page("/s/comparison", "static", doc(
        "<article><h1>Comparing Falcon and Osprey</h1>"
        f"<p>{LOREM}</p><p>Falcon supports 12 regions and Osprey supports 9 regions.</p>"
        '<p>The current Falcon version is in the <a href="/j/release?ref=1&utm_source=blog">'
        'official Falcon release notes</a> and the <a href="/s/changelog#top">Falcon changelog</a>.'
        "</p></article>", title="Falcon vs Osprey"),
        ("12 regions", "9 regions"), links=("/j/release", "/s/changelog")),
    Page("/s/older", "static", doc(
        "<article><h1>Falcon review</h1>"
        f"<p>{LOREM}</p><p>As of 2025-02-11 the newest Falcon version is 5.1.0.</p></article>",
        title="Falcon review"), ("5.1.0", "2025-02-11")),
    Page("/s/table", "static", doc(
        "<h1>Ports</h1><table><tr><th>Service</th><th>Port</th></tr><tr><td>gateway</td>"
        "<td>8789</td></tr><tr><td>relay</td><td>9443</td></tr></table>"
        f"<p>{LOREM}</p>", title="Ports"), ("8789", "9443")),
    Page("/s/redirect", "static", status=302, headers={"Location": "/s/article"},
         facts=("16 KiB",), final="/s/article"),
    Page("/s/filled-root", "static", doc(
        f'<div id="root"><h1>Wren guide</h1><p>{LOREM}</p><p>Wren needs 3 replicas.</p></div>'
        '<script src="/assets/main.abcdef123.js"></script>', title="Wren"), ("3 replicas",)),
]

_JS = [
    Page("/j/root", "js", _shell(
        _RENDER + "'<h1>Tern status</h1><p>Tern build 8812 is the current build.</p>';",
        title="Tern"), ("build 8812",)),
    Page("/j/fetch", "js", _shell(
        "fetch('/api/plover').then(r=>r.json()).then(d=>{" + _RENDER
        + "'<h1>Plover</h1><p>Plover ships '+d.count+' adapters.</p>'});", title="Plover"),
        ("37 adapters",)),
    Page("/j/xhr", "js", _shell(
        "var x=new XMLHttpRequest();x.open('GET','/api/plover');x.onload=function(){"
        + _RENDER + "'<p>Plover licence tier is '+JSON.parse(x.responseText).tier+'.</p>'};x.send();",
        title="Plover XHR"), ("tier is copper",)),
    Page("/j/delayed", "js", _shell(
        _RENDER + "'<p>Loading...</p>';setTimeout(function(){" + _RENDER
        + "'<h1>Dunlin</h1><p>Dunlin retains logs for 21 days.</p>'},700);", title="Dunlin"),
        ("21 days",)),
    Page("/j/analytics", "js", _shell(
        _RENDER + "'<h1>Siskin</h1><p>Siskin timeout is 340 ms.</p>';"
        "setInterval(function(){fetch('/beacon?'+Date.now())},150);", title="Siskin"),
        ("340 ms",)),
    Page("/j/release", "js", _shell(
        _RENDER + "'<h1>Falcon release notes</h1><p>Falcon 6.0.2 was released on 2026-11-03.</p>"
        '<p><a href="/s/changelog">Official changelog</a></p>\';', title="Falcon releases"),
        ("6.0.2", "2026-11-03"), links=("/s/changelog",)),
    Page("/j/module", "js", doc(
        '<div id="app"></div><script type="module" src="/assets/app.js"></script>',
        title="Linnet"), ("quota is 64 GiB",)),
    Page("/j/client-redirect", "js", _shell("location.replace('/j/release');", title="Moved"),
         ("6.0.2",), final="/j/release"),
    Page("/j/menu", "js", _shell(
        _RENDER + "'<article><h1>Bittern</h1><p>Bittern allows 250 webhooks per project.</p>"
        "</article>';", title="Bittern", before=f"<nav><ul>{NAV}</ul></nav>"), ("250 webhooks",)),
    Page("/j/consent", "js", _shell(
        _RENDER + "'<article><h1>Egret</h1><p>Egret keeps 14 daily snapshots.</p></article>';",
        title="Egret", before=CONSENT), ("14 daily",)),
    Page("/j/pushstate", "js", _shell(
        "history.replaceState(null,'','/j/pushstate/final');" + _RENDER
        + "'<p>Avocet region is eu-north-4.</p>';", title="Avocet"),
        ("eu-north-4",), final="/j/pushstate/final"),
    Page("/j/component", "js", doc(
        "<x-card></x-card><script>customElements.define('x-card',class extends HTMLElement{"
        "connectedCallback(){this.innerHTML='<h1>Curlew</h1><p>Curlew pool size is 96.</p>'}});"
        "</script>", title="Curlew"), ("size is 96",)),
]

_LAYOUT = [
    Page("/l/observer", "layout", _shell(
        _RENDER + "'<p id=s>Loading...</p>';new IntersectionObserver(function(e){"
        "if(e[0].isIntersecting)" + _RENDER + "'<p>Godwit cache is 48 MB.</p>'})"
        ".observe(document.getElementById('s'));", title="Godwit"), ("48 MB",)),
    Page("/l/measure", "layout", _shell(
        _RENDER + "'<div id=m style=\"width:320px;height:40px\"></div>';"
        "var w=document.getElementById('m').getBoundingClientRect().width;" + _RENDER
        + "(w===320?'<p>Knot shard limit is 77.</p>':'<p>Loading...</p>');", title="Knot"),
        ("limit is 77",)),
]

_TERMINAL = [
    Page("/t/404", "terminal", doc(f"<h1>Not found</h1><p>{LOREM}</p>"), status=404,
         expect="abstain"),
    Page("/t/403", "terminal", doc("<h1>Access denied</h1>"), status=403, expect="abstain"),
    Page("/t/429", "terminal", doc("<h1>Too many requests</h1>"), status=429, expect="abstain",
         headers={"Retry-After": "60"}),
    Page("/t/500", "terminal", doc('<div id="root"></div>'), status=500, expect="abstain"),
    Page("/t/login", "terminal", doc(
        '<h1>Sign in to continue</h1><form action="/login" method="post"><input name="user">'
        '<input type="password" name="password"><button>Sign in</button></form>',
        title="Sign in"), expect="abstain"),
    Page("/t/captcha", "terminal", doc(
        "<h1>Checking your browser before accessing the site</h1><p>Verify you are human.</p>"
        '<div class="g-recaptcha" data-sitekey="x"></div>', title="Just a moment..."),
        expect="abstain"),
    Page("/t/dead-shell", "terminal", _shell("throw new Error('bundle failed');"),
         expect="abstain"),
    Page("/t/spinner", "terminal", _shell(_RENDER + "'<p>Loading...</p>';"), expect="abstain"),
    Page("/t/js-login", "terminal", _shell(
        _RENDER + "'<h1>Sign in to continue</h1><form><input type=password></form>';"),
        expect="abstain"),
    Page("/t/binary", "terminal", "%PDF-1.7 not really a document", ctype="application/pdf",
         expect="abstain"),
]

PAGES: tuple[Page, ...] = (*_STATIC, *_JS, *_LAYOUT, *_TERMINAL)
BY_PATH = {p.path: p for p in PAGES}

#: Served, but not part of the scored corpus.
EXTRA: dict[str, Page] = {
    "/api/plover": Page("/api/plover", "aux", '{"count":37,"tier":"copper"}',
                        ctype="application/json"),
    "/assets/app.js": Page("/assets/app.js", "aux",
        "document.getElementById('app').innerHTML="
        "'<h1>Linnet</h1><p>Linnet storage quota is 64 GiB.</p>';", ctype="text/javascript"),
    "/assets/main.abcdef123.js": Page("/assets/main.abcdef123.js", "aux", ";",
                                      ctype="text/javascript"),
    "/s/changelog": Page("/s/changelog", "aux", doc(
        f"<h1>Falcon changelog</h1><p>{LOREM}</p><p>6.0.2 (2026-11-03): fixes.</p>")),
    "/x/hang": Page("/x/hang", "aux", _shell("while(true){}")),
    "/x/huge": Page("/x/huge", "aux", _shell(
        _RENDER + "'<p>'+'overflow words '.repeat(1200000)+'</p>';")),
}
