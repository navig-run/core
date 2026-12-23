"""The bundled Deck nginx configs must tell the daemon who the real client is.

nginx proxies to the daemon from 127.0.0.1. ``_request_is_local`` treats a loopback
peer that carries NO forwarding header as the local desktop, and ``/api/events`` skips
Telegram initData for a trusted local desktop. The SSE location used to omit
``X-Forwarded-For``, so any remote request through the bundled proxy (with no
``Origin``) read the event stream as if it were the operator's own machine.

Each proxied location must OVERWRITE the header with ``$remote_addr``: the daemon takes
the first hop, so ``$proxy_add_x_forwarded_for`` would let a client prepend
``127.0.0.1`` itself.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from navig.gateway.deck.auth import _request_is_local

_NGINX = Path(__file__).resolve().parents[3] / "apps" / "deck" / "deploy" / "nginx"
_CONFIGS = [_NGINX / "navig-deck.conf", _NGINX / "default.conf.template"]
_LOCATION = re.compile(r"^[ \t]*location\s+([^{\n]+?)\s*\{(.*?)\n\s*\}", re.S | re.M)


def _proxied_locations(text: str) -> list[tuple[str, str]]:
    code = re.sub(r"#[^\n]*", "", text)
    return [
        (m.group(1), m.group(2)) for m in _LOCATION.finditer(code) if "proxy_pass" in m.group(2)
    ]


@pytest.mark.parametrize("conf", _CONFIGS, ids=lambda p: p.name)
def test_every_proxied_location_overwrites_x_forwarded_for(conf: Path) -> None:
    locations = _proxied_locations(conf.read_text(encoding="utf-8"))
    names = [name for name, _ in locations]
    # Scan floor: the SSE route is the one that was missing it.
    assert "= /api/events" in names, names
    assert len(locations) >= 4, names
    for name, body in locations:
        assert re.search(r"proxy_set_header\s+X-Forwarded-For\s+\$remote_addr\s*;", body), (
            f"{conf.name}: location {name} does not set X-Forwarded-For $remote_addr"
        )
        assert "$proxy_add_x_forwarded_for" not in body, f"{conf.name}: location {name} appends"


def test_forwarded_remote_client_through_loopback_proxy_is_not_local() -> None:
    bare = SimpleNamespace(headers={}, remote="127.0.0.1")
    proxied = SimpleNamespace(headers={"X-Forwarded-For": "203.0.113.7"}, remote="127.0.0.1")
    assert _request_is_local(bare) is True  # why the header is load-bearing
    assert _request_is_local(proxied) is False
