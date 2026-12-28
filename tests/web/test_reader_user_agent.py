"""Who the page reader says it is: NAVIG to Wikimedia, which refuses anything else, and to nobody else."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from navig.net.ssrf import SsrfPolicy
from navig.tools import adaptive_read, web


@pytest.mark.parametrize(
    "url",
    [
        "https://ru.wikipedia.org/wiki/X", "https://en.m.wikipedia.org/", "https://www.wikidata.org/wiki/Q1",
        "https://EN.WIKIPEDIA.ORG./wiki/X", "https://mediawiki.org/",
    ],
)
def test_wikimedia_is_told_who_reads(url):
    assert web.user_agent_for(url).startswith("NAVIG/")
    assert "+https://navig.run" in web.user_agent_for(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/", "https://notwikipedia.org/", "https://wikipedia.org.evil.example/",
        "https://evil.example/wikipedia.org", "https://wikipedia.org@evil.example/", "not a url",
    ],
)
def test_no_other_site_is(url):
    assert web.user_agent_for(url, "browser") == "browser"


def test_the_name_does_not_follow_a_redirect_to_another_site(monkeypatch):
    seen = {}

    def answer(request):
        seen[request.url.host] = request.headers["user-agent"]
        if request.url.host == "en.wikipedia.org":
            return httpx.Response(302, headers={"location": "https://other.example/"})
        return httpx.Response(200, text="<p>hi</p>", headers={"content-type": "text/html"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), follow_redirects=False)
    )
    monkeypatch.setattr(adaptive_read, "check_url", lambda *_a: None)
    asyncio.run(adaptive_read._http_get("https://en.wikipedia.org/wiki/X", SsrfPolicy()))
    assert seen["en.wikipedia.org"].startswith("NAVIG/")
    assert seen["other.example"] == adaptive_read._USER_AGENT
