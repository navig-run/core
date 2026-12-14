"""Contract: POST /api/deck/license/paste answers in the shape navig.run/activate reads.

The activation page (web/www/app/activate/activate-form.tsx) POSTs ``{token}`` to the
local daemon and then reads, on success, ``effective_tier``, ``host_limit``,
``subscription_active`` and ``billing_period``; on failure, an HTTP 400 carrying
``reason`` (the verifier's code) or ``error`` (the route's own input check), which
``web/www/app/activate/activation-failure.ts`` maps to plain language.

Until this file, that exchange was only ever exercised with a stubbed ``fetch`` in the
browser, so a renamed field here would have shipped green on both sides. The tokens are
real NAVIG-LICENSE-v1 tokens signed with an ephemeral Ed25519 key, the same technique
tests/security/test_verify_license.py uses.

Isolation: a successful paste WRITES ``license.key``, and the status it returns would
prefer a dev override (``~/.navig/dev/license-override.json``) — both are pointed away
from the operator's real files.
"""

from __future__ import annotations

import datetime as _dt
import json
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

_KEY_ID = "k0_dev"

# The refusal codes activation-failure.ts knows. scripts/test/www-activation-links.test.mjs
# holds the other half: every code keys.py can return has a message on the page.
_PAGE_KNOWN_REASONS = {
    "malformed",
    "invalid_signature",
    "revoked",
    "unsupported_version",
    "missing",
}


@pytest.fixture()
def signer(monkeypatch):
    """An ephemeral Ed25519 key whose public half the verifier trusts as ``k0_dev``."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    import navig.license.keys as keys_mod

    sk = Ed25519PrivateKey.generate()
    pub = sk.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    orig = keys_mod.get_public_key
    monkeypatch.setattr(
        keys_mod, "get_public_key", lambda kid: pub if kid == _KEY_ID else orig(kid)
    )

    def sign(payload: dict) -> str:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        body_b64 = keys_mod._b64url_encode(body)
        sig = keys_mod._b64url_encode(sk.sign(body_b64.encode("ascii")))
        return f"NAVIG-LICENSE-v1:{body_b64}.{sig}"

    return sign


@pytest.fixture(autouse=True)
def isolated_license(tmp_path, monkeypatch):
    """Keep the paste's write and the status read off the operator's real files."""
    import navig.license as lic

    key_file = tmp_path / "license.key"
    monkeypatch.setattr(lic, "license_path", lambda: key_file)
    monkeypatch.setattr(lic, "_read_dev_override_raw", lambda: None)
    monkeypatch.setattr(lic, "_CACHED_STATUS", None)
    monkeypatch.setattr(lic, "_CACHED_TOKEN", None)
    return key_file


def _payload(tier: str = "pro") -> dict:
    from navig.license.quota import TIER_CAPABILITIES, TIER_HOST_LIMIT

    now = _dt.datetime.now(tz=_dt.timezone.utc)
    return {
        "license_version": 1,
        "license_id": str(uuid4()),
        "tier": tier,
        "hosts": TIER_HOST_LIMIT.get(tier, 1),
        "capabilities": list(TIER_CAPABILITIES.get(tier, ("core_ops",))),
        "commercial_use": True,
        "billing_period": "annual",
        "issued_at": now.isoformat(),
        "subscription_until": (now + _dt.timedelta(days=180)).isoformat(),
        "entitlements_perpetual": {"modules": []},
        "branding": None,
        "signature_key_id": _KEY_ID,
        "buyer_email": "test@example.com",
    }


async def _post(body) -> tuple[int, dict]:
    pytest.importorskip("aiohttp")
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from navig.gateway.deck.routes.license import handle_deck_license_paste

    app = web.Application()
    app.router.add_post("/api/deck/license/paste", handle_deck_license_paste)
    async with TestClient(TestServer(app)) as client:
        kwargs = {"data": body} if isinstance(body, str) else {"json": body}
        resp = await client.post("/api/deck/license/paste", **kwargs)
        return resp.status, await resp.json()


@pytest.mark.asyncio
async def test_a_valid_token_activates_and_returns_the_fields_the_page_shows(
    signer, isolated_license
):
    token = signer(_payload("pro"))
    status, body = await _post({"token": f"  {token}\n"})

    assert status == 200, body
    assert body["ok"] is True
    assert body["effective_tier"] == "pro"
    assert isinstance(body["host_limit"], int)
    assert body["subscription_active"] is True
    assert body["billing_period"] == "annual"
    assert isolated_license.read_text(encoding="utf-8").strip() == token, (
        "the token was not persisted"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_token, reason",
    [
        (lambda sign: "not-a-license", "malformed"),
        (lambda sign: sign(_payload())[:-6] + "AAAAAA", "invalid_signature"),
        (lambda sign: sign({**_payload(), "license_version": 9}), "unsupported_version"),
    ],
    ids=["malformed", "tampered", "future-version"],
)
async def test_a_refused_token_is_a_400_with_a_reason_the_page_knows(
    signer, isolated_license, make_token, reason
):
    status, body = await _post({"token": make_token(signer)})

    assert status == 400, body
    assert body["ok"] is False
    assert body["reason"] == reason
    assert body["reason"] in _PAGE_KNOWN_REASONS
    assert not isolated_license.exists(), "a refused token must never be written to disk"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, error",
    [
        ({"token": "   "}, "missing 'token'"),
        ("{not json", "invalid_json"),
        ('["a"]', "expected object"),
    ],
    ids=["blank-token", "bad-json", "not-an-object"],
)
async def test_route_input_errors_are_a_400_with_the_error_strings_the_page_maps(body, error):
    status, payload = await _post(body)

    assert status == 400, payload
    assert payload["ok"] is False
    assert payload["error"] == error
